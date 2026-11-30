"""Importación y consulta de la información contable exportada desde SIIGO."""

from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO
import re
import threading
import unicodedata
import math
from zoneinfo import ZoneInfo

from flask import jsonify, request, send_file, current_app
from flask_login import current_user, login_required
from markupsafe import escape
from sqlalchemy import func, or_
from sqlalchemy.orm import selectinload
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.utils import secure_filename
from openpyxl import load_workbook

# Estado en memoria de la importacion de clientes en segundo plano.
_ESTADO_CARGA_CLIENTES = {}
_CARGA_CLIENTES_LOCK = threading.Lock()

from app.models import (
    ClienteComercial,
    ChatCarteraHilo,
    ChatCarteraMensaje,
    SiigoCarga,
    SiigoCliente,
    SiigoComprobante,
    SiigoCuentaContable,
    SiigoCuentaReporte,
    SiigoMovimiento,
    SiigoSeguimientoCartera,
    SiigoComprobantePago,
    SiigoComprobantePagoRecibido,
    ConfiguracionPrejuridico,
    TasaInteresMora,
    Vendedor,
    PrefacturaComercial,
    db,
)
from app.routes import contable_bp
from app.security import get_permission_names_for_user


from app.clientes_scope import es_administrador, clientes_visibles, vendedor_actual
from app.clientes_maestro import bloquear_maestros, identificacion


def _clientes_informe():
    query = clientes_visibles()
    # El filtro nunca amplía el alcance del usuario vendedor.
    vendedor = request.args.get('vendedor_id')
    if vendedor == 'sin_asignar':
        query = query.filter(ClienteComercial.vendedor_id.is_(None))
    elif vendedor:
        query = query.filter(ClienteComercial.vendedor_id == int(vendedor))
    contacto = request.args.get('contacto_id', type=int)
    if contacto:
        from app.models import ContactoCliente
        query = query.filter(ClienteComercial.contactos.any(ContactoCliente.id == contacto))
    return query


def _alcance_movimiento():
    if es_administrador() and not request.args.get('vendedor_id') and not request.args.get('contacto_id'):
        return True
    nits = [identificacion(c.nit) for c in _clientes_informe() if c.nit]
    normalizado = func.upper(func.regexp_replace(func.split_part(SiigoMovimiento.identificacion, '-', 1), '[^a-zA-Z0-9]', '', 'g'))
    return normalizado.in_(nits)


def _coincidencias_cliente_cartera(texto):
    texto = _texto(texto)
    if not texto:
        return set()
    like = f'%{texto}%'
    nit_normalizado = identificacion(texto)
    nit_maestro_normalizado = func.upper(func.regexp_replace(
        func.split_part(func.coalesce(ClienteComercial.nit, ''), '-', 1),
        '[^a-zA-Z0-9]', '', 'g',
    ))
    condiciones = [
        ClienteComercial.nit.ilike(like),
        ClienteComercial.razon_social.ilike(like),
        ClienteComercial.nombre_comercial.ilike(like),
    ]
    if nit_normalizado:
        condiciones.append(nit_maestro_normalizado.ilike(f'%{nit_normalizado}%'))
    return {
        identificacion(nit)
        for nit, in _clientes_informe()
            .with_entities(ClienteComercial.nit)
            .filter(or_(*condiciones))
            .all()
        if nit
    }


def _comprobantes_visibles(query=None):
    query = SiigoComprobante.query if query is None else query
    return query.filter(SiigoComprobante.movimientos.any(_alcance_movimiento()))


@contable_bp.route('/filtros-clientes', methods=['GET'])
@login_required
def filtros_clientes():
    _requiere_ventas()
    from app.models import ContactoCliente, clientes_contactos
    visibles = clientes_visibles().with_entities(ClienteComercial.id).subquery()
    vendedores = db.session.query(Vendedor.id, Vendedor.nombre).join(
        ClienteComercial, ClienteComercial.vendedor_id == Vendedor.id,
    ).join(visibles, visibles.c.id == ClienteComercial.id).distinct().order_by(Vendedor.nombre.asc()).all()
    contactos = db.session.query(ContactoCliente.id, ContactoCliente.nombre, ContactoCliente.vendedor_id).join(
        clientes_contactos, clientes_contactos.c.contacto_id == ContactoCliente.id,
    ).join(visibles, visibles.c.id == clientes_contactos.c.cliente_id).distinct().order_by(ContactoCliente.nombre.asc()).all()
    return jsonify(es_administrador=es_administrador(),
                   vendedores=[{'id': pk, 'nombre': nombre} for pk, nombre in vendedores],
                   contactos=[{'id': pk, 'nombre': nombre, 'vendedor_id': vendedor_id} for pk, nombre, vendedor_id in contactos])


TIPOS_COMPROBANTE_PERMITIDOS = {'FV', 'RC', 'NC', 'ND', 'DF', 'AC'}
CLASIFICACIONES_REPORTE_VENTAS = {'INGRESO', 'NOTA_CREDITO', 'IVA_GENERADO'}
REFERENCIA_FACTURA_RE = re.compile(r'\b(FV-\d+-[A-Z0-9]+(?:-[A-Z0-9]+)*)\b', re.IGNORECASE)
APLICACIONES_CARTERA = {'RC': 'recaudado', 'AC': 'ajustes_ac', 'NC': 'notas_credito', 'ND': 'notas_debito'}
FECHA_REFERENCIA_RE = re.compile(r'(?:fecha|date):\s*(\d{2}/\d{2}/\d{4})', re.IGNORECASE)


def _texto(value):
    return str(value).strip() if value is not None else ''


def _normalizar(value):
    text = unicodedata.normalize('NFD', _texto(value).lower())
    return ''.join(char for char in text if unicodedata.category(char) != 'Mn')


def _nombre_control_facturacion(value):
    texto = _normalizar(value)
    # Primero se separan los puntos de abreviaturas como A.S.A.S. / S.A.S.
    texto = re.sub(r'[.,/\\-]+', ' ', texto)
    # Las razones sociales pueden llegar como SAS, S.A.S., A S.A.S., LTDA, etc.
    # Se quita el sufijo jurídico para comparar el nombre comercial real.
    texto = re.sub(r'(?:a\s*)?s\s*a\s*s\s*$', '', texto)
    texto = re.sub(r'(?:l\s*t\s*d\s*a|e\s*u|s\s*a)\s*$', '', texto)
    return re.sub(r'[^a-z0-9]', '', texto)


def _normalizar_encabezado(value):
    """Acepta encabezados SIIGO incluso cuando Excel reemplaza una tilde por U+FFFD."""
    encabezado = _normalizar(value).replace('\ufffd', '')
    equivalencias = {
        'fecha elaboracin': 'fecha elaboracion',
        'cdigo': 'codigo',
        'cdigo contable': 'codigo contable',
        'dbito': 'debito',
        'crdito': 'credito',
        'identificacin': 'identificacion',
        'descripcin': 'descripcion',
        'direccin': 'direccion',
        'categora': 'categoria',
        'relacin con': 'relacion con',
        'verificacin': 'verificacion',
    }
    return equivalencias.get(encabezado, encabezado)


def _decimal(value):
    if value in (None, ''):
        return Decimal('0')
    texto = str(value).strip()
    if ',' in texto:
        texto = texto.replace('.', '').replace(',', '.')
    try:
        return Decimal(texto)
    except InvalidOperation as exc:
        raise ValueError(f'Valor monetario inválido: {value}') from exc


def _fecha(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    for formato in ('%d/%m/%Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(_texto(value), formato).date()
        except ValueError:
            continue
    raise ValueError(f'Fecha inválida: {value}')


def _referencia_factura(descripcion):
    referencias = {match.upper() for match in REFERENCIA_FACTURA_RE.findall(_texto(descripcion))}
    return next(iter(referencias)) if len(referencias) == 1 else None


def _fecha_hora_gestion(fecha_gestion):
    ahora = datetime.now(ZoneInfo('America/Bogota'))
    return datetime.combine(fecha_gestion, ahora.time().replace(microsecond=0))


def _fecha_vencimiento(descripcion):
    match = FECHA_REFERENCIA_RE.search(_texto(descripcion))
    return _fecha(match.group(1)) if match else None


def _tipo_cartera(tipo, codigo):
    """SIIGO exporta los ajustes antiguos como CC-AC y los nuevos como AC-1."""
    return 'AC' if tipo == 'CC' and codigo == 'AC' else tipo


def _referencia_movimiento(comprobante, movimiento):
    campos = (
        (movimiento.descripcion, movimiento.detalle) if comprobante.tipo_documento == 'RC'
        else (movimiento.detalle, movimiento.descripcion)
    )
    for campo in campos:
        if REFERENCIA_FACTURA_RE.search(_texto(campo)):
            return _referencia_factura(campo)
    return None


def _es_base_factura(comprobante, referencia):
    return comprobante.tipo_documento == 'FV' and (
        not referencia or referencia == f'FV-{comprobante.codigo_comprobante}-{comprobante.numero_comprobante}'
    )


def _movimiento_cartera(comprobante, movimiento):
    return {
        'comprobante': f'{comprobante.tipo_documento}-{comprobante.codigo_comprobante}-{comprobante.numero_comprobante}',
        'secuencia': movimiento.secuencia,
        'fecha': comprobante.fecha_elaboracion.isoformat(),
        'debito': float(movimiento.debito),
        'credito': float(movimiento.credito),
    }


def _cancelaciones_cartera(fecha_corte, identificaciones=None):
    """Cruza toda línea de cartera con su factura, sin restringir el tipo de documento.

    Solo se toma la cuenta por cobrar: sumar también bancos, ingresos o retenciones
    duplicaría las contrapartidas del mismo asiento. La FV base se suma por separado.
    """
    query = db.session.query(SiigoComprobante, SiigoMovimiento).join(SiigoMovimiento).filter(
            _alcance_movimiento(),
        SiigoMovimiento.codigo_contable == '13050501',
        SiigoComprobante.fecha_elaboracion <= fecha_corte,
        SiigoMovimiento.credito != SiigoMovimiento.debito,
    )
    if identificaciones is not None:
        identificacion_normalizada = func.upper(func.regexp_replace(
            func.split_part(func.coalesce(SiigoMovimiento.identificacion, ''), '-', 1),
            r'[.\s]', '', 'g',
        ))
        query = query.filter(identificacion_normalizada.in_({_nit_cartera(valor) for valor in identificaciones}))
    for comprobante, movimiento in query.all():
        referencia = _referencia_movimiento(comprobante, movimiento)
        if _es_base_factura(comprobante, referencia):
            continue
        valor = movimiento.credito - movimiento.debito
        yield comprobante, movimiento, referencia, valor


def _mismo_tercero_cartera(factura, movimiento):
    return factura is not None and (
        not factura['identificacion'] or not movimiento.identificacion
        or _nit_cartera(factura['identificacion']) == _nit_cartera(movimiento.identificacion)
    )


def _archivo_comprobante_pago(archivo):
    nombre = secure_filename(archivo.filename or '')
    contenido = archivo.read(10 * 1024 * 1024 + 1)
    if not nombre or len(nombre) > 255 or not contenido:
        raise ValueError('El comprobante debe tener nombre y contenido.')
    if len(contenido) > 10 * 1024 * 1024:
        raise ValueError('Cada comprobante puede pesar mÃ¡ximo 10 MB.')
    extension = nombre.rsplit('.', 1)[-1].lower()
    mime = None
    if extension == 'pdf' and contenido.startswith(b'%PDF-'):
        mime = 'application/pdf'
    elif extension in {'jpg', 'jpeg'} and contenido.startswith(b'\xff\xd8\xff'):
        mime = 'image/jpeg'
    elif extension == 'png' and contenido.startswith(b'\x89PNG\r\n\x1a\n'):
        mime = 'image/png'
    elif extension == 'webp' and contenido[:4] == b'RIFF' and contenido[8:12] == b'WEBP':
        mime = 'image/webp'
    if mime is None:
        raise ValueError('Use un comprobante PDF o una imagen JPG, PNG o WebP vÃ¡lida.')
    return nombre, mime, len(contenido), contenido


def _estado_actualizacion_comprobantes():
    """Resume la vigencia con base en la fecha contable, no en la del archivo."""
    hoy = datetime.now(ZoneInfo('America/Bogota')).date()
    fecha_ultimo_comprobante = _comprobantes_visibles(
        db.session.query(func.max(SiigoComprobante.fecha_elaboracion))
    ).filter(SiigoComprobante.fecha_elaboracion <= hoy).scalar()
    fecha_minima_requerida = hoy - timedelta(days=1)
    al_dia = bool(
        fecha_ultimo_comprobante
        and fecha_ultimo_comprobante >= fecha_minima_requerida
    )
    return {
        'fecha_ultimo_comprobante': fecha_ultimo_comprobante.isoformat() if fecha_ultimo_comprobante else None,
        'fecha_minima_requerida': fecha_minima_requerida.isoformat(),
        'al_dia': al_dia,
        'dias_atraso': max((fecha_minima_requerida - fecha_ultimo_comprobante).days, 0)
        if fecha_ultimo_comprobante else None,
    }


def _puede_usar_ventas():
    if getattr(current_user, 'is_easy', False) or getattr(getattr(current_user, 'role', None), 'nombre', None) == 'Administrador':
        return True
    permisos = get_permission_names_for_user(current_user)
    return bool({
        'menu_ventas',
        'menu_cartera',
        'menu_comercial',
        'comercial_section_cartera',
        'comercial_clientes_read',
    }.intersection(permisos))


def _requiere_ventas():
    if not _puede_usar_ventas():
        raise PermissionError('No tienes permiso para consultar o cargar información de ventas.')


def _leer_excel():
    archivo = request.files.get('archivo')
    if archivo is None or not archivo.filename:
        raise ValueError('Debe seleccionar un archivo Excel.')
    if not archivo.filename.lower().endswith('.xlsx'):
        raise ValueError('Solo se aceptan archivos .xlsx.')

    contenido = archivo.read()
    if not contenido:
        raise ValueError('El archivo está vacío.')
    try:
        import openpyxl
        libro = openpyxl.load_workbook(BytesIO(contenido), read_only=True, data_only=True)
        hoja = libro.active
        # Algunas exportaciones SIIGO declaran solo la columna A aunque tengan más datos.
        hoja.reset_dimensions()
        filas = list(hoja.iter_rows(values_only=True))
        libro.close()
    except Exception as exc:
        raise ValueError(f'No fue posible leer el archivo Excel: {exc}') from exc
    return archivo.filename, contenido, filas


def _indice_encabezados(filas, requeridos):
    required = {_normalizar_encabezado(value) for value in requeridos}
    for index, fila in enumerate(filas):
        headers = [_normalizar_encabezado(value) for value in fila]
        if required.issubset(set(headers)):
            return index, {header: position for position, header in enumerate(headers) if header}
    raise ValueError(f'No se encontraron las columnas requeridas: {", ".join(requeridos)}.')


def _valor(fila, columns, name):
    index = columns.get(_normalizar_encabezado(name))
    return fila[index] if index is not None and index < len(fila) else None


def _crear_carga(tipo_archivo, nombre_archivo, contenido):
    digest = sha256(contenido).hexdigest()
    existente = SiigoCarga.query.filter_by(hash_archivo=digest).first()
    if existente:
        if tipo_archivo == existente.tipo_archivo == 'COMPROBANTES':
            # Completa tipos antes omitidos (AC y CC-AC); conserva la clave de origen.
            return existente
        raise ValueError(f'Este archivo ya fue cargado el {existente.created_at:%Y-%m-%d %H:%M}.')
    carga = SiigoCarga(
        tipo_archivo=tipo_archivo,
        nombre_archivo=nombre_archivo,
        hash_archivo=digest,
        usuario_id=current_user.id,
    )
    db.session.add(carga)
    db.session.flush()
    return carga


def _extraer_comprobantes(filas, inicio):
    """Agrupa las secuencias de SIIGO bajo su fila separadora de comprobante."""
    actual = None
    for fila in filas[inicio:]:
        first = _texto(fila[0] if fila else None)
        if first.startswith('Comprobante:'):
            if actual and actual['lineas']:
                yield actual
            match = re.match(r'^Comprobante:\s*([^\-\s]+)-([^\-\s]+)-(.+?)\s*$', first)
            if not match:
                raise ValueError(f'Formato de comprobante no reconocido: {first}')
            tipo, codigo, numero = (group.strip() for group in match.groups())
            actual = {'tipo': tipo, 'codigo': codigo, 'numero': numero, 'lineas': []}
        elif actual and isinstance(fila[0] if fila else None, (int, float)):
            actual['lineas'].append(fila)
    if actual and actual['lineas']:
        yield actual


def _comprobante_relevante(documento, columns):
    return (
        _tipo_cartera(documento['tipo'], documento['codigo']) in TIPOS_COMPROBANTE_PERMITIDOS
        or any(_texto(_valor(linea, columns, 'Codigo contable')) == '13050501'
               for linea in documento['lineas'])
    )


def _asegurar_clientes_comprobantes(documentos, columns, carga_id):
    terceros = {}
    for documento in documentos:
        for linea in documento['lineas']:
            nit = identificacion(_valor(linea, columns, 'Identificacion'))
            nombre = _texto(_valor(linea, columns, 'Nombre tercero'))
            if nit and nombre and nit not in terceros:
                terceros[nit] = {
                    'razon_social': nombre[:200],
                    'sucursal': (_texto(_valor(linea, columns, 'Sucursal')) or '0')[:30],
                }
    if not terceros:
        return 0

    bloquear_maestros()
    existentes = {
        identificacion(cliente.nit)
        for cliente in ClienteComercial.query.with_entities(ClienteComercial.nit).all()
        if cliente.nit
    }
    creados = 0
    for nit, datos in terceros.items():
        if nit in existentes:
            continue
        db.session.add(ClienteComercial(
            nit=nit,
            razon_social=datos['razon_social'],
            sucursal=datos['sucursal'],
            importado_siigo=True,
            carga_id=carga_id,
            medio_autorizacion='WHATSAPP',
        ))
        existentes.add(nit)
        creados += 1
    return creados


def _guardar_comprobantes_en_lote(carga, filas, header_row, columns):
    """Evita miles de consultas individuales que pueden agotar el tiempo web."""
    documentos = list(_extraer_comprobantes(filas, header_row + 1))
    permitidos = [documento for documento in documentos if _comprobante_relevante(documento, columns)]
    existentes = {
        (tipo, codigo, numero)
        for tipo, codigo, numero in db.session.query(
            SiigoComprobante.tipo_documento,
            SiigoComprobante.codigo_comprobante,
            SiigoComprobante.numero_comprobante,
        ).filter(SiigoComprobante.tipo_documento.in_({documento['tipo'] for documento in permitidos})).all()
    }
    imported = movements = 0
    total_debito = total_credito = Decimal('0')

    for documento in permitidos:
        key = (documento['tipo'], documento['codigo'], documento['numero'])
        if key in existentes:
            continue
        fecha = _fecha(_valor(documento['lineas'][0], columns, 'Fecha elaboracion'))
        document_debito = sum((_decimal(_valor(line, columns, 'Debito')) for line in documento['lineas']), Decimal('0'))
        document_credito = sum((_decimal(_valor(line, columns, 'Credito')) for line in documento['lineas']), Decimal('0'))
        if document_debito.quantize(Decimal('0.01')) != document_credito.quantize(Decimal('0.01')):
            reference = '-'.join(key)
            raise ValueError(f'El comprobante {reference} no cuadra: dÃ©bito {document_debito} / crÃ©dito {document_credito}.')

        comprobante = SiigoComprobante(
            tipo_documento=documento['tipo'], codigo_comprobante=documento['codigo'], numero_comprobante=documento['numero'],
            fecha_elaboracion=fecha, total_debito=document_debito, total_credito=document_credito, carga_id=carga.id,
        )
        for line in documento['lineas']:
            comprobante.movimientos.append(SiigoMovimiento(
                secuencia=int(_valor(line, columns, 'Secuencia')),
                codigo_contable=_texto(_valor(line, columns, 'Codigo contable')),
                cuenta_contable=_texto(_valor(line, columns, 'Cuenta contable')),
                identificacion=_texto(_valor(line, columns, 'Identificacion')) or None,
                sucursal=_texto(_valor(line, columns, 'Sucursal')) or None,
                nombre_tercero=_texto(_valor(line, columns, 'Nombre tercero')) or None,
                descripcion=_texto(_valor(line, columns, 'Descripcion')) or None,
                detalle=_texto(_valor(line, columns, 'Detalle')) or None,
                centro_costo=_texto(_valor(line, columns, 'Centro de costo')) or None,
                debito=_decimal(_valor(line, columns, 'Debito')),
                credito=_decimal(_valor(line, columns, 'Credito')),
            ))
            movements += 1
        db.session.add(comprobante)
        existentes.add(key)
        imported += 1
        total_debito += document_debito
        total_credito += document_credito

    if not imported:
        raise ValueError('El archivo no contiene comprobantes nuevos de ventas o con movimientos de cartera. No se duplicaron registros.')
    clientes_creados = _asegurar_clientes_comprobantes(permitidos, columns, carga.id)
    carga.registros_leidos = len(documentos)
    carga.registros_importados += imported
    carga.registros_omitidos = len(documentos) - carga.registros_importados
    carga.total_debito += total_debito
    carga.total_credito += total_credito
    db.session.commit()
    return jsonify({'mensaje': 'Comprobantes cargados correctamente.', 'comprobantes': imported, 'movimientos': movements, 'omitidos': len(documentos) - imported, 'clientes_creados': clientes_creados})


@contable_bp.route('/resumen', methods=['GET'])
@login_required
def resumen():
    try:
        _requiere_ventas()
        return jsonify({
            'clientes': _clientes_informe().count(),
            'clientes_sin_vendedor': _clientes_informe().filter(ClienteComercial.vendedor_id.is_(None)).count(),
            'cuentas': SiigoCuentaContable.query.count(),
            'comprobantes': _comprobantes_visibles().count(),
            'movimientos': SiigoMovimiento.query.filter(_alcance_movimiento()).count(),
            'vigencia_comprobantes': _estado_actualizacion_comprobantes(),
            'cargas': [
                {
                    'tipo': carga.tipo_archivo,
                    'archivo': carga.nombre_archivo,
                    'fecha': carga.created_at.strftime('%Y-%m-%d %H:%M'),
                    'importados': carga.registros_importados,
                    'omitidos': carga.registros_omitidos,
                }
                for carga in (SiigoCarga.query.order_by(SiigoCarga.created_at.desc(), SiigoCarga.id.desc()).limit(10).all() if es_administrador() else [])
            ],
        })
    except PermissionError as exc:
        return jsonify({'error': str(exc)}), 403


@contable_bp.route('/cargar-clientes', methods=['POST'])
@login_required
def cargar_clientes():
    """Importa el maestro de clientes desde el Excel EN SEGUNDO PLANO.

    El import es largo (miles de clientes/contactos); ejecutarlo dentro del
    request agotaria el timeout HTTP. Se lanza en un hilo con su propio contexto
    de aplicacion y se responde de inmediato; el avance se consulta con
    GET /estado-carga-clientes."""
    try:
        _requiere_ventas()
        from app.routes.comercial import _is_admin_user
        if not _is_admin_user():
            raise PermissionError('La importacion global del maestro requiere un administrador.')
        if str(request.form.get('reemplazar', '')).strip().lower() in {'1', 'true', 'si', 'yes'}:
            raise ValueError('El maestro se actualiza conservando clientes y relaciones. El reemplazo destructivo no está permitido.')

        with _CARGA_CLIENTES_LOCK:
            if _ESTADO_CARGA_CLIENTES.get('estado') == 'en_proceso':
                return jsonify({'error': 'Ya hay una importacion de clientes en curso. Espera a que termine.'}), 409

        # Leer el archivo AQUI (mientras el request esta vivo); el hilo no tiene request.
        nombre_archivo, contenido, filas = _leer_excel()
        usuario_id = current_user.id
        app_obj = current_app._get_current_object()

        with _CARGA_CLIENTES_LOCK:
            _ESTADO_CARGA_CLIENTES.clear()
            _ESTADO_CARGA_CLIENTES.update({
                'estado': 'en_proceso',
                'archivo': nombre_archivo,
                'iniciado': datetime.now(ZoneInfo('America/Bogota')).isoformat(),
                'resumen': None,
                'error': None,
            })

        hilo = threading.Thread(
            target=_ejecutar_carga_clientes,
            args=(app_obj, filas, contenido, nombre_archivo, usuario_id),
            daemon=True,
        )
        hilo.start()
        return jsonify({'mensaje': 'Importacion de clientes iniciada. Consulta el estado para ver el avance.', 'estado': 'en_proceso'}), 202
    except (ValueError, PermissionError) as exc:
        return jsonify({'error': str(exc)}), 400 if isinstance(exc, ValueError) else 403
    except Exception as exc:
        return jsonify({'error': f'No fue posible iniciar la carga de clientes: {exc}'}), 500


def _ejecutar_carga_clientes(app_obj, filas, contenido, nombre_archivo, usuario_id):
    from app.clientes_maestro import importar_clientes
    with app_obj.app_context():
        try:
            resumen = importar_clientes(filas, contenido, nombre_archivo, usuario_id)
            db.session.commit()
            with _CARGA_CLIENTES_LOCK:
                _ESTADO_CARGA_CLIENTES.update({
                    'estado': 'completado',
                    'resumen': resumen,
                    'finalizado': datetime.now(ZoneInfo('America/Bogota')).isoformat(),
                })
        except Exception as exc:
            db.session.rollback()
            with _CARGA_CLIENTES_LOCK:
                _ESTADO_CARGA_CLIENTES.update({
                    'estado': 'error',
                    'error': str(exc),
                    'finalizado': datetime.now(ZoneInfo('America/Bogota')).isoformat(),
                })
        finally:
            db.session.remove()


@contable_bp.route('/estado-carga-clientes', methods=['GET'])
@login_required
def estado_carga_clientes():
    try:
        _requiere_ventas()
        from app.routes.comercial import _is_admin_user
        if not _is_admin_user():
            raise PermissionError('Solo un administrador puede consultar la carga del maestro.')
        with _CARGA_CLIENTES_LOCK:
            estado = dict(_ESTADO_CARGA_CLIENTES) if _ESTADO_CARGA_CLIENTES else {'estado': 'inactivo'}
        return jsonify(estado)
    except PermissionError as exc:
        return jsonify({'error': str(exc)}), 403


@contable_bp.route('/cargar-cuentas', methods=['POST'])
@login_required
def cargar_cuentas():
    try:
        _requiere_ventas()
        nombre_archivo, contenido, filas = _leer_excel()
        header_row, columns = _indice_encabezados(filas, ['Código', 'Nombre'])
        carga = _crear_carga('CUENTAS', nombre_archivo, contenido)
        creados = actualizados = 0

        for fila in filas[header_row + 1:]:
            codigo = _texto(_valor(fila, columns, 'Código'))
            nombre = _texto(_valor(fila, columns, 'Nombre'))
            if not codigo or not nombre:
                continue
            cuenta = SiigoCuentaContable.query.filter_by(codigo=codigo).first()
            fields = {
                'nombre': nombre,
                'categoria': _texto(_valor(fila, columns, 'Categoría')) or None,
                'clase': _texto(_valor(fila, columns, 'Clase')) or None,
                'relacion_con': _texto(_valor(fila, columns, 'Relación con')) or None,
                'maneja_vencimientos': _texto(_valor(fila, columns, 'Maneja vencimientos')) or None,
                'activo': _normalizar(_valor(fila, columns, 'Activo')) in {'si', 'sí', 'true', '1'},
                'carga_id': carga.id,
            }
            if cuenta is None:
                db.session.add(SiigoCuentaContable(codigo=codigo, **fields))
                creados += 1
            else:
                for field, value in fields.items():
                    setattr(cuenta, field, value)
                actualizados += 1

        carga.registros_leidos = len(filas) - header_row - 1
        carga.registros_importados = creados + actualizados
        db.session.commit()
        return jsonify({'mensaje': 'Plan de cuentas cargado correctamente.', 'creados': creados, 'actualizados': actualizados})
    except (ValueError, PermissionError) as exc:
        db.session.rollback()
        return jsonify({'error': str(exc)}), 400 if isinstance(exc, ValueError) else 403
    except Exception as exc:
        db.session.rollback()
        return jsonify({'error': f'No fue posible cargar cuentas: {exc}'}), 500


@contable_bp.route('/cargar-comprobantes', methods=['POST'])
@login_required
def cargar_comprobantes():
    try:
        _requiere_ventas()
        nombre_archivo, contenido, filas = _leer_excel()
        try:
            header_row, columns = _indice_encabezados(filas, ['Secuencia', 'Fecha elaboración', 'Código contable', 'Débito', 'Crédito'])
        except ValueError as exc:
            raise ValueError(
                'No se reconoce el formato del archivo. Para cargar comprobantes, '
                'en SIIGO vaya a Reportes - Versiones anteriores reportes - Comprobantes detallados, use Agrupar, '
                'seleccione el período que desea actualizar y exporte el informe a Excel (.xlsx). '
                'El informe Consecutivo de comprobantes no contiene el detalle requerido. '
                f'Detalle de validación: {exc}'
            ) from exc
        carga = _crear_carga('COMPROBANTES', nombre_archivo, contenido)
        return _guardar_comprobantes_en_lote(carga, filas, header_row, columns)

    except (ValueError, PermissionError) as exc:
        db.session.rollback()
        return jsonify({'error': str(exc)}), 400 if isinstance(exc, ValueError) else 403
    except Exception as exc:
        db.session.rollback()
        return jsonify({'error': f'No fue posible cargar comprobantes: {exc}'}), 500


@contable_bp.route('/clientes', methods=['GET'])
@login_required
def consultar_clientes():
    try:
        _requiere_ventas()
        search = _texto(request.args.get('q'))
        query = _clientes_informe()
        if search:
            like = f'%{search}%'
            nit_normalizado = identificacion(search)
            nit_maestro_normalizado = func.upper(func.regexp_replace(
                func.split_part(func.coalesce(ClienteComercial.nit, ''), '-', 1),
                '[^a-zA-Z0-9]', '', 'g',
            ))
            condiciones = [
                ClienteComercial.nit.ilike(like),
                ClienteComercial.razon_social.ilike(like),
                ClienteComercial.nombre_comercial.ilike(like),
            ]
            if nit_normalizado:
                condiciones.append(nit_maestro_normalizado.ilike(f'%{nit_normalizado}%'))
            query = query.filter(or_(*condiciones))
        items = query.order_by(ClienteComercial.razon_social).all()
        clientes = [{
            'id': item.id,
            'identificacion': item.nit,
            'sucursal': item.sucursal,
            'nombre': item.razon_social,
            'ciudad': item.ciudad,
            'estado': item.estado_cliente,
            'vendedor_id': item.vendedor_id,
            'vendedor_nombre': item.vendedor.nombre if item.vendedor else 'Sin vendedor asignado',
        } for item in items]
        return jsonify({'clientes': clientes})
    except PermissionError as exc:
        return jsonify({'error': str(exc)}), 403


@contable_bp.route('/comprobantes', methods=['GET'])
@login_required
def consultar_comprobantes():
    try:
        _requiere_ventas()
        query = _comprobantes_visibles()
        tipo = _texto(request.args.get('tipo')).upper()
        numero = _texto(request.args.get('numero'))
        desde = _texto(request.args.get('desde'))
        hasta = _texto(request.args.get('hasta'))
        cliente = _texto(request.args.get('cliente'))
        if tipo == 'AC':
            query = query.filter(or_(
                SiigoComprobante.tipo_documento == 'AC',
                (SiigoComprobante.tipo_documento == 'CC') & (SiigoComprobante.codigo_comprobante == 'AC'),
            ))
        elif tipo:
            query = query.filter_by(tipo_documento=tipo)
        if numero:
            query = query.filter(SiigoComprobante.numero_comprobante.ilike(f'%{numero}%'))
        if desde:
            query = query.filter(SiigoComprobante.fecha_elaboracion >= _fecha(desde))
        if hasta:
            query = query.filter(SiigoComprobante.fecha_elaboracion <= _fecha(hasta))
        if cliente:
            like = f'%{cliente}%'
            query = query.join(SiigoMovimiento).filter(_alcance_movimiento(), or_(SiigoMovimiento.identificacion.ilike(like), SiigoMovimiento.nombre_tercero.ilike(like))).distinct()
        items = query.order_by(SiigoComprobante.fecha_elaboracion.desc()).limit(200).all()
        movimientos_visibles = {item.id: SiigoMovimiento.query.filter(SiigoMovimiento.comprobante_id == item.id, _alcance_movimiento()).all() for item in items}
        comprobantes = [{
            'tipo': item.tipo_documento, 'codigo': item.codigo_comprobante, 'numero': item.numero_comprobante,
            'fecha': item.fecha_elaboracion.isoformat(), 'debito': float(sum(m.debito for m in movimientos_visibles[item.id])), 'credito': float(sum(m.credito for m in movimientos_visibles[item.id])),
            'movimientos': len(movimientos_visibles[item.id]),
        } for item in items]
        if request.args.get('formato') == 'xlsx':
            filas = [[f"{item['tipo']}-{item['codigo']}-{item['numero']}", item['fecha'],
                      item['movimientos'], item['debito'], item['credito']] for item in comprobantes]
            return _workbook_response('consulta_por_cliente.xlsx',
                                      [('Consulta', ['Documento', 'Fecha', 'Movimientos', 'Debito', 'Credito'], filas)])
        return jsonify({'comprobantes': comprobantes})
    except (ValueError, PermissionError) as exc:
        return jsonify({'error': str(exc)}), 400 if isinstance(exc, ValueError) else 403

@contable_bp.route('/control-facturacion-periodo', methods=['GET'])
@login_required
def control_facturacion_periodo():
    try:
        _requiere_ventas()
        desde = _fecha(request.args.get('fecha_desde'))
        hasta = _fecha(request.args.get('fecha_hasta'))
        if not desde or not hasta or desde > hasta:
            return jsonify({'error': 'Debe indicar un periodo valido.'}), 400
        inicio_facturas = hasta + timedelta(days=1)

        sabanas = PrefacturaComercial.query.filter(
            func.date(PrefacturaComercial.fecha_desde) == desde,
            func.date(PrefacturaComercial.fecha_hasta) == hasta,
            PrefacturaComercial.origen == 'ATENCIONES',
            PrefacturaComercial.forma_pago.in_(['CREDITO', 'MIXTO']),
        ).all()
        # Una sola prefactura vigente por NIT: la última actualización es la válida.
        sabanas_por_nit = {}
        sabanas_sin_nit = {}
        for sabana in sabanas:
            nit_sabana = identificacion(sabana.cliente.nit) if sabana.cliente and sabana.cliente.nit else ''
            clave_sabana = nit_sabana or _nombre_control_facturacion(sabana.nombre_empresa)
            destino = sabanas_por_nit if nit_sabana else sabanas_sin_nit
            anterior = destino.get(clave_sabana)
            if anterior is None or ((sabana.updated_at or sabana.created_at or datetime.min), sabana.id) > ((anterior.updated_at or anterior.created_at or datetime.min), anterior.id):
                destino[clave_sabana] = sabana
        sabanas = list(sabanas_por_nit.values()) + list(sabanas_sin_nit.values())
        facturas = SiigoComprobante.query.filter(
            SiigoComprobante.tipo_documento == 'FV',
            SiigoComprobante.codigo_comprobante == '2',
            SiigoComprobante.fecha_elaboracion >= inicio_facturas,
        ).options(selectinload(SiigoComprobante.movimientos)).all()
        notas_credito = SiigoComprobante.query.filter(
            SiigoComprobante.tipo_documento == 'NC',
        ).options(selectinload(SiigoComprobante.movimientos)).all()
        nc_por_factura = {}
        for nota in notas_credito:
            for movimiento_nc in nota.movimientos:
                referencia_nc = _referencia_movimiento(nota, movimiento_nc)
                if referencia_nc and movimiento_nc.codigo_contable == '13050501':
                    nc_por_factura[referencia_nc] = nc_por_factura.get(referencia_nc, Decimal('0')) + (movimiento_nc.credito or 0) - (movimiento_nc.debito or 0)
        notas_debito = SiigoComprobante.query.filter(
            SiigoComprobante.tipo_documento.in_(['ND', 'DF']),
        ).options(selectinload(SiigoComprobante.movimientos)).all()
        nd_por_factura = {}
        for nota in notas_debito:
            for movimiento_nd in nota.movimientos:
                referencia_nd = _referencia_movimiento(nota, movimiento_nd)
                if referencia_nd and movimiento_nd.codigo_contable == '13050501':
                    nd_por_factura[referencia_nd] = nd_por_factura.get(referencia_nd, Decimal('0')) + (movimiento_nd.debito or 0) - (movimiento_nd.credito or 0)
        por_nit = {}
        por_nombre = {}
        for sabana in sabanas:
            nit = identificacion(sabana.cliente.nit) if sabana.cliente and sabana.cliente.nit else ''
            nombre = _nombre_control_facturacion(sabana.nombre_empresa)
            item = {'sabana': sabana, 'nit': nit, 'nombre': nombre, 'facturas': []}
            if nit:
                por_nit.setdefault(nit, []).append(item)
            if nombre:
                por_nombre.setdefault(nombre, []).append(item)

        filas = []
        usadas = set()
        for factura in facturas:
            movimientos = factura.movimientos
            movimiento = next((m for m in movimientos if m.identificacion), movimientos[0] if movimientos else None)
            nits_factura = {identificacion(m.identificacion) for m in movimientos if m.identificacion and identificacion(m.identificacion)}
            nombres_factura = {_nombre_control_facturacion(m.nombre_tercero) for m in movimientos if m.nombre_tercero and _nombre_control_facturacion(m.nombre_tercero)}
            nit = identificacion(movimiento.identificacion) if movimiento and movimiento.identificacion else (next(iter(nits_factura), '') if nits_factura else '')
            nombre = _nombre_control_facturacion(movimiento.nombre_tercero if movimiento else '')
            candidatos = [item for clave in nits_factura for item in por_nit.get(clave, [])]
            metodo = 'NIT' if candidatos else ''
            if not candidatos:
                candidatos = [item for clave in nombres_factura for item in por_nombre.get(clave, [])]
                metodo = 'NOMBRE' if candidatos else ''
            valor = sum((m.debito or 0) - (m.credito or 0) for m in movimientos if m.codigo_contable == '13050501')
            referencia_factura = f'FV-{factura.codigo_comprobante}-{factura.numero_comprobante}'
            valor_nc = nc_por_factura.get(referencia_factura.upper(), Decimal('0'))
            valor_nd = nd_por_factura.get(referencia_factura.upper(), Decimal('0'))
            valor_neto = valor - valor_nc + valor_nd
            if candidatos:
                # Una factura nunca se replica contra varias prefacturas.
                item = candidatos[0]
                item['facturas'].append((factura, valor_neto, valor_nc, valor_nd, metodo))
                usadas.add(item['sabana'].id)
            else:
                filas.append({'estado': 'FACTURADO_SIN_SABANA', 'nit': nit, 'empresa': movimiento.nombre_tercero if movimiento else '', 'valor_sabana': 0, 'valor_factura': float(valor_neto), 'notas_credito': float(valor_nc), 'notas_debito': float(valor_nd), 'diferencia': None, 'factura': f'FV-2-{factura.numero_comprobante}', 'fecha_factura': factura.fecha_elaboracion.isoformat(), 'metodo': ''})
        todos_items = {id(item['sabana']): item for items in list(por_nit.values()) + list(por_nombre.values()) for item in items}
        for item in todos_items.values():
            sabana = item['sabana']
            if not item['facturas']:
                filas.append({'estado': 'SABANA_SIN_FACTURAR', 'nit': item['nit'], 'empresa': sabana.nombre_empresa, 'valor_sabana': float(sabana.valor_total or 0), 'valor_factura': 0, 'diferencia': None, 'factura': '', 'fecha_factura': '', 'metodo': ''})
            for factura, valor, valor_nc, valor_nd, metodo in item['facturas']:
                diferencia = float(sabana.valor_total or 0) - float(valor)
                estado = 'FACTURADO' if abs(diferencia) <= float(request.args.get('tolerancia') or 1) else 'DIFERENCIA_VALOR'
                filas.append({'estado': estado, 'nit': item['nit'], 'empresa': sabana.nombre_empresa, 'valor_sabana': float(sabana.valor_total or 0), 'valor_factura': float(valor), 'notas_credito': float(valor_nc), 'notas_debito': float(valor_nd), 'diferencia': diferencia, 'factura': f'FV-2-{factura.numero_comprobante}', 'fecha_factura': factura.fecha_elaboracion.isoformat(), 'metodo': metodo})
        respuesta = {'fecha_desde': desde.isoformat(), 'fecha_hasta': hasta.isoformat(), 'inicio_facturas': inicio_facturas.isoformat(), 'tolerancia': float(request.args.get('tolerancia') or 1), 'filas': filas, 'totales': {'sabanas': len(sabanas), 'facturas': len(facturas)}}
        if request.args.get('formato') == 'xlsx':
            orden = {'FACTURADO': 1, 'DIFERENCIA_VALOR': 2, 'SABANA_SIN_FACTURAR': 3, 'FACTURADO_SIN_SABANA': 4}
            filas.sort(key=lambda f: (orden.get(f.get('estado'), 99), f.get('empresa') or '', f.get('factura') or ''))
            encabezados = ['Estado', 'NIT', 'Empresa', 'Valor prefactura', 'Factura', 'Fecha factura', 'Valor factura', 'Diferencia', 'Método']
            encabezados = encabezados[:7] + ['Notas credito', 'Notas debito'] + encabezados[7:]
            filas.sort(key=lambda f: (_normalizar(f.get('empresa')), f.get('factura') or ''))
            filas_excel = [[f.get('estado'), f.get('nit'), f.get('empresa'), f.get('valor_sabana'), f.get('factura'), f.get('fecha_factura'), f.get('valor_factura'), f.get('notas_credito', 0), f.get('notas_debito', 0), f.get('diferencia'), f.get('metodo')] for f in filas]
            def fila_excel(f):
                return [f.get('estado'), f.get('nit'), f.get('empresa'), f.get('valor_sabana'), f.get('factura'), f.get('fecha_factura'), f.get('valor_factura'), f.get('notas_credito', 0), f.get('notas_debito', 0), f.get('diferencia'), f.get('metodo')]
            cruces = sorted((f for f in filas if f.get('estado') in {'FACTURADO', 'DIFERENCIA_VALOR'}), key=lambda f: _normalizar(f.get('empresa')))
            sin_facturar = sorted((f for f in filas if f.get('estado') == 'SABANA_SIN_FACTURAR'), key=lambda f: _normalizar(f.get('empresa')))
            facturadas_sin_prefactura = sorted((f for f in filas if f.get('estado') == 'FACTURADO_SIN_SABANA'), key=lambda f: _normalizar(f.get('empresa')))
            hojas = [
                ('Cruces', encabezados, [fila_excel(f) for f in cruces]),
                ('Sin facturar', encabezados, [fila_excel(f) for f in sin_facturar]),
                ('Facturada sin prefactura', encabezados, [fila_excel(f) for f in facturadas_sin_prefactura]),
            ]
            return _workbook_response('control_facturacion_periodo.xlsx', hojas)
        return jsonify(respuesta)
    except (ValueError, PermissionError) as exc:
        return jsonify({'error': str(exc)}), 400 if isinstance(exc, ValueError) else 403
    except Exception:
        current_app.logger.exception('Error generando control de facturacion por periodo')
        return jsonify({'error': 'No fue posible generar el control de facturacion. Revise el registro de errores del servidor.'}), 500


@contable_bp.route('/comparativo-clientes', methods=['GET'])
@login_required
def comparativo_clientes():
    try:
        _requiere_ventas()
        periodo_a_desde = _fecha(request.args.get('periodo_a_desde'))
        periodo_a_hasta = _fecha(request.args.get('periodo_a_hasta'))
        periodo_b_desde = _fecha(request.args.get('periodo_b_desde'))
        periodo_b_hasta = _fecha(request.args.get('periodo_b_hasta'))
        fecha_corte_cartera = _fecha(request.args.get('fecha_corte_cartera')) if request.args.get('fecha_corte_cartera') else periodo_b_hasta
        if periodo_a_desde > periodo_a_hasta or periodo_b_desde > periodo_b_hasta:
            raise ValueError('La fecha inicial no puede ser posterior a la fecha final.')

        def terceros_del_periodo(desde, hasta):
            rows = db.session.query(SiigoComprobante, SiigoMovimiento).join(SiigoMovimiento).filter(
                _alcance_movimiento(),
                SiigoComprobante.tipo_documento == 'FV',
                SiigoComprobante.fecha_elaboracion.between(desde, hasta),
                SiigoMovimiento.identificacion.isnot(None),
                SiigoMovimiento.codigo_contable == '13050501',
                SiigoMovimiento.debito != SiigoMovimiento.credito,
            ).all()
            resultado = {}
            for comprobante, movimiento in rows:
                identificacion = movimiento.identificacion
                clave = _nit_cartera(identificacion)
                if not clave:
                    continue
                item = resultado.setdefault(clave, {
                    'clave': clave,
                    'identificacion': identificacion,
                    'nombre': movimiento.nombre_tercero or '',
                    'facturas': 0,
                    'facturacion': Decimal('0'),
                    'identificaciones_raw': set(),
                    '_facturas_periodo': {},
                })
                item['identificaciones_raw'].add(identificacion)
                if movimiento.nombre_tercero and (not item['nombre'] or len(movimiento.nombre_tercero) > len(item['nombre'])):
                    item['nombre'] = movimiento.nombre_tercero
                referencia = _referencia_movimiento(comprobante, movimiento)
                if not _es_base_factura(comprobante, referencia):
                    continue
                referencia = referencia or f'FV-{comprobante.codigo_comprobante}-{comprobante.numero_comprobante}'
                factura = item['_facturas_periodo'].setdefault(comprobante.id, {
                    'referencia': referencia,
                    'fecha': comprobante.fecha_elaboracion,
                    'valor': Decimal('0'),
                })
                factura['valor'] += movimiento.debito - movimiento.credito
            for item in resultado.values():
                facturas_periodo = list(item['_facturas_periodo'].values())
                item['facturas'] = len(facturas_periodo)
                item['facturacion'] = sum((factura['valor'] for factura in facturas_periodo), Decimal('0'))
                if facturas_periodo:
                    ordenadas = sorted(facturas_periodo, key=lambda factura: (factura['fecha'], factura['referencia']))
                    primera = ordenadas[0]
                    ultima = ordenadas[-1]
                    item['primera_factura_fecha'] = primera['fecha'].isoformat()
                    item['primera_factura_numero'] = primera['referencia']
                    item['primera_factura_valor'] = primera['valor']
                    item['ultima_factura_fecha'] = ultima['fecha'].isoformat()
                    item['ultima_factura_numero'] = ultima['referencia']
                    item['ultima_factura_valor'] = ultima['valor']
            return resultado

        periodo_a = terceros_del_periodo(periodo_a_desde, periodo_a_hasta)
        periodo_b = terceros_del_periodo(periodo_b_desde, periodo_b_hasta)
        nuevos = sorted((periodo_b[key] for key in periodo_b.keys() - periodo_a.keys()), key=lambda item: item['nombre'])
        no_volvieron = sorted((periodo_a[key] for key in periodo_a.keys() - periodo_b.keys()), key=lambda item: item['nombre'])

        identificaciones = sorted({
            identificacion
            for item in [*nuevos, *no_volvieron]
            for identificacion in item.get('identificaciones_raw', set())
        })
        facturas_cartera = {}
        pagos_sin_factura = {}
        if identificaciones:
            filas_factura = db.session.query(SiigoComprobante, SiigoMovimiento).join(SiigoMovimiento).filter(
            _alcance_movimiento(),
                SiigoComprobante.tipo_documento == 'FV',
                SiigoMovimiento.codigo_contable == '13050501',
                SiigoMovimiento.identificacion.in_(identificaciones),
                SiigoComprobante.fecha_elaboracion <= fecha_corte_cartera,
                SiigoMovimiento.debito != SiigoMovimiento.credito,
            ).all()
            for comprobante, movimiento in filas_factura:
                referencia = _referencia_movimiento(comprobante, movimiento)
                if not _es_base_factura(comprobante, referencia):
                    continue
                referencia = referencia or f'FV-{comprobante.codigo_comprobante}-{comprobante.numero_comprobante}'
                factura = facturas_cartera.setdefault(referencia, {
                    'identificacion': movimiento.identificacion,
                    'clave': _nit_cartera(movimiento.identificacion),
                    'valor': Decimal('0'),
                    'pagado': Decimal('0'),
                })
                factura['valor'] += movimiento.debito - movimiento.credito

            for comprobante, movimiento, referencia, valor in _cancelaciones_cartera(fecha_corte_cartera, identificaciones):
                factura = facturas_cartera.get(referencia)
                if not _mismo_tercero_cartera(factura, movimiento):
                    clave_pago = _nit_cartera(movimiento.identificacion)
                    pagos_sin_factura[clave_pago] = pagos_sin_factura.get(clave_pago, Decimal('0')) + valor
                else:
                    factura['pagado'] += valor

        def cartera_cliente(item):
            cartera = Decimal('0')
            pagos_pendientes = pagos_sin_factura.get(item['clave'], Decimal('0'))
            for factura in facturas_cartera.values():
                if factura['clave'] != item['clave']:
                    continue
                saldo = factura['valor'] - factura['pagado']
                cartera += max(saldo, Decimal('0'))
                pagos_pendientes += max(-saldo, Decimal('0'))
            return cartera, pagos_pendientes

        for item in [*nuevos, *no_volvieron]:
            cartera_item, pagos_pendientes_item = cartera_cliente(item)
            item['cartera'] = cartera_item
            item['pagos_pendientes_conciliar'] = pagos_pendientes_item

        def totales(items):
            return {
                'facturacion': float(sum((item['facturacion'] for item in items), Decimal('0'))),
                'cartera': float(sum((item.get('cartera', Decimal('0')) for item in items), Decimal('0'))),
                'pagos_pendientes_conciliar': float(sum((item.get('pagos_pendientes_conciliar', Decimal('0')) for item in items), Decimal('0'))),
            }

        def serializar_item(item):
            return {
                'identificacion': item['identificacion'],
                'nombre': item['nombre'],
                'facturas': item['facturas'],
                'facturacion': float(item['facturacion']),
                'primera_factura_fecha': item.get('primera_factura_fecha'),
                'primera_factura_numero': item.get('primera_factura_numero'),
                'primera_factura_valor': float(item.get('primera_factura_valor', Decimal('0'))),
                'ultima_factura_fecha': item.get('ultima_factura_fecha'),
                'ultima_factura_numero': item.get('ultima_factura_numero'),
                'ultima_factura_valor': float(item.get('ultima_factura_valor', Decimal('0'))),
                'cartera': float(item.get('cartera', Decimal('0'))),
                'pagos_pendientes_conciliar': float(item.get('pagos_pendientes_conciliar', Decimal('0'))),
            }

        data = {
            'clientes_periodo_a': len(periodo_a),
            'clientes_periodo_b': len(periodo_b),
            'nuevos': [serializar_item(item) for item in nuevos],
            'no_volvieron': [serializar_item(item) for item in no_volvieron],
            'totales_nuevos': totales(nuevos),
            'totales_no_volvieron': totales(no_volvieron),
            'fecha_cartera': fecha_corte_cartera.isoformat(),
        }
        if request.args.get('formato') == 'xlsx':
            def filas_clientes(items):
                return [[item['identificacion'], item['nombre'], item['facturas'], item.get('facturacion', 0),
                         item.get('primera_factura_fecha'), item.get('primera_factura_numero'),
                         item.get('primera_factura_valor', 0), item.get('ultima_factura_fecha'),
                         item.get('ultima_factura_numero'), item.get('ultima_factura_valor', 0),
                         item.get('cartera', 0), item.get('pagos_pendientes_conciliar', 0)] for item in items]
            no_volvieron_con_deuda = [item for item in data['no_volvieron'] if item.get('cartera', 0) > 0]
            no_volvieron_sin_deuda = [item for item in data['no_volvieron'] if item.get('cartera', 0) <= 0]
            resumen = [
                ['Periodo 1 anterior desde', periodo_a_desde.isoformat()],
                ['Periodo 1 anterior hasta', periodo_a_hasta.isoformat()],
                ['Periodo 2 actual desde', periodo_b_desde.isoformat()],
                ['Periodo 2 actual hasta', periodo_b_hasta.isoformat()],
                ['Clientes periodo 1 anterior', data['clientes_periodo_a']],
                ['Clientes periodo 2 actual', data['clientes_periodo_b']],
                ['Clientes nuevos', len(data['nuevos'])],
                ['Clientes que no volvieron', len(data['no_volvieron'])],
                ['No volvieron con deuda', len(no_volvieron_con_deuda)],
                ['No volvieron sin deuda', len(no_volvieron_sin_deuda)],
                ['Fecha cartera', data['fecha_cartera']],
                ['Facturacion nuevos', data['totales_nuevos']['facturacion']],
                ['Cartera nuevos', data['totales_nuevos']['cartera']],
                ['Abonos por conciliar nuevos', data['totales_nuevos']['pagos_pendientes_conciliar']],
                ['Facturacion no volvieron', data['totales_no_volvieron']['facturacion']],
                ['Cartera no volvieron', data['totales_no_volvieron']['cartera']],
                ['Abonos por conciliar no volvieron', data['totales_no_volvieron']['pagos_pendientes_conciliar']],
            ]
            return _workbook_response(
                'comparativo_clientes.xlsx',
                [
                    ('Resumen', ['Concepto', 'Valor'], resumen),
                    ('Clientes nuevos', ['Identificacion', 'Cliente', 'Facturas', 'Facturacion', 'Primera factura fecha', 'Primera factura nro', 'Primera factura valor', 'Ultima factura fecha', 'Ultima factura nro', 'Ultima factura valor', 'Cartera', 'Abonos por conciliar'], filas_clientes(data['nuevos'])),
                    ('No volvieron con deuda', ['Identificacion', 'Cliente', 'Facturas', 'Facturacion', 'Primera factura fecha', 'Primera factura nro', 'Primera factura valor', 'Ultima factura fecha', 'Ultima factura nro', 'Ultima factura valor', 'Cartera', 'Abonos por conciliar'], filas_clientes(no_volvieron_con_deuda)),
                    ('No volvieron sin deuda', ['Identificacion', 'Cliente', 'Facturas', 'Facturacion', 'Primera factura fecha', 'Primera factura nro', 'Primera factura valor', 'Ultima factura fecha', 'Ultima factura nro', 'Ultima factura valor', 'Cartera', 'Abonos por conciliar'], filas_clientes(no_volvieron_sin_deuda)),
                ],
            )
        return jsonify(data)
    except (ValueError, PermissionError) as exc:
        return jsonify({'error': str(exc)}), 400 if isinstance(exc, ValueError) else 403


@contable_bp.route('/configuracion-ventas', methods=['GET', 'POST'])
@login_required
def configuracion_ventas():
    try:
        _requiere_ventas()
        if request.method == 'POST':
            data = request.get_json() or {}
            codigo = _texto(data.get('codigo_contable'))
            clasificacion = _texto(data.get('clasificacion')).upper()
            if not codigo or clasificacion not in CLASIFICACIONES_REPORTE_VENTAS:
                raise ValueError('Debe indicar una cuenta y una clasificación válida.')
            item = SiigoCuentaReporte.query.filter_by(codigo_contable=codigo).first()
            if item is None:
                item = SiigoCuentaReporte(codigo_contable=codigo, clasificacion=clasificacion)
                db.session.add(item)
            item.clasificacion = clasificacion
            item.activo = bool(data.get('activo', True))
            db.session.commit()

        configuradas = SiigoCuentaReporte.query.order_by(SiigoCuentaReporte.clasificacion, SiigoCuentaReporte.codigo_contable).all()
        nombres = {
            cuenta.codigo: cuenta.nombre
            for cuenta in SiigoCuentaContable.query.filter(
                SiigoCuentaContable.codigo.in_([item.codigo_contable for item in configuradas])
            ).all()
        } if configuradas else {}
        return jsonify({'cuentas': [{
            'codigo': item.codigo_contable,
            'nombre': nombres.get(item.codigo_contable, ''),
            'clasificacion': item.clasificacion,
            'activo': item.activo,
        } for item in configuradas]})
    except (ValueError, PermissionError) as exc:
        db.session.rollback()
        return jsonify({'error': str(exc)}), 400 if isinstance(exc, ValueError) else 403


def _excel_ventas_mensuales(data):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    nombres_meses = ['', 'Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio',
                     'Julio', 'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre']
    workbook = Workbook()
    hoja = workbook.active
    hoja.title = 'Analisis de ventas'
    hoja.append(['Analisis de ventas', data['anio']])
    hoja.append(['Incluye notas credito', 'Si' if data['incluir_nc'] else 'No'])
    hoja.append(['Incluye impuesto', 'Si' if data['incluir_iva'] else 'No'])
    hoja.append([])
    hoja.append(['Mes', 'Ventas PREVENT'])
    for item in data['meses']:
        hoja.append([nombres_meses[item['mes']], item['valor']])
    hoja.append(['Total', data['total']])

    hoja_cuentas = workbook.create_sheet('Cuentas')
    hoja_cuentas.append(['Cuentas utilizadas'])
    for cuenta in data['cuentas']:
        hoja_cuentas.append([cuenta])

    header_fill = PatternFill('solid', fgColor='D9EAF7')
    for sheet in workbook.worksheets:
        header_row = 5 if sheet.title == 'Analisis de ventas' else 1
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for cell in sheet[header_row]:
            cell.font = Font(bold=True)
            cell.fill = header_fill
        for row in sheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, (int, float)):
                    cell.number_format = '#,##0.00'
        for column in sheet.columns:
            width = max(len(str(cell.value or '')) for cell in column) + 2
            sheet.column_dimensions[get_column_letter(column[0].column)].width = min(max(width, 12), 40)

    archivo = BytesIO()
    workbook.save(archivo)
    archivo.seek(0)
    return archivo


def _workbook_response(nombre_archivo, hojas):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    workbook.remove(workbook.active)
    header_fill = PatternFill('solid', fgColor='D9EAF7')
    for titulo, encabezados, filas in hojas:
        hoja = workbook.create_sheet(titulo[:31])
        hoja.append(encabezados)
        for fila in filas:
            hoja.append(fila)
        for cell in hoja[1]:
            cell.font = Font(bold=True)
            cell.fill = header_fill
        for row in hoja.iter_rows():
            for cell in row:
                if isinstance(cell.value, (int, float)):
                    cell.number_format = '#,##0.00'
        for column in hoja.columns:
            width = max(len(str(cell.value or '')) for cell in column) + 2
            hoja.column_dimensions[get_column_letter(column[0].column)].width = min(max(width, 12), 45)
    archivo = BytesIO()
    workbook.save(archivo)
    archivo.seek(0)
    return send_file(archivo, as_attachment=True, download_name=nombre_archivo,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@contable_bp.route('/ventas-mensuales', methods=['GET'])
@login_required
def ventas_mensuales():
    try:
        _requiere_ventas()
        anio = int(request.args.get('anio', datetime.now().year))
        if anio < 2000 or anio > 2100:
            raise ValueError('El año debe estar entre 2000 y 2100.')
        incluir_nc = _texto(request.args.get('incluir_nc')).lower() in {'1', 'true', 'si', 'yes', 'on'}
        incluir_iva = _texto(request.args.get('incluir_iva')).lower() in {'1', 'true', 'si', 'yes', 'on'}
        configuracion = SiigoCuentaReporte.query.filter_by(activo=True).all()
        ingresos = {item.codigo_contable for item in configuracion if item.clasificacion == 'INGRESO'}
        notas_credito = {item.codigo_contable for item in configuracion if item.clasificacion == 'NOTA_CREDITO'}
        iva = {item.codigo_contable for item in configuracion if item.clasificacion == 'IVA_GENERADO'}
        if not ingresos:
            raise ValueError('No hay cuentas de ingreso configuradas para el informe.')
        cuentas = set(ingresos)
        tipos = {'FV'}
        if incluir_nc:
            cuentas.update(notas_credito)
            tipos.add('NC')
        if incluir_iva:
            cuentas.update(iva)

        valor = func.coalesce(SiigoMovimiento.credito, 0) - func.coalesce(SiigoMovimiento.debito, 0)
        mes = func.extract('month', SiigoComprobante.fecha_elaboracion)
        rows = db.session.query(mes, func.sum(valor)).join(SiigoComprobante).filter(
            _alcance_movimiento(),
            SiigoComprobante.tipo_documento.in_(tipos),
            func.extract('year', SiigoComprobante.fecha_elaboracion) == anio,
            SiigoMovimiento.codigo_contable.in_(cuentas),
        ).group_by(mes).order_by(mes).all()
        totales = {int(numero_mes): float(total or 0) for numero_mes, total in rows}
        data = {
            'anio': anio,
            'incluir_nc': incluir_nc,
            'incluir_iva': incluir_iva,
            'cuentas': sorted(cuentas),
            'meses': [{'mes': mes_numero, 'valor': totales.get(mes_numero, 0)} for mes_numero in range(1, 13)],
            'total': sum(totales.values()),
        }
        if request.args.get('formato') == 'xlsx':
            archivo = _excel_ventas_mensuales(data)
            return send_file(archivo, as_attachment=True,
                             download_name=f'analisis_ventas_{anio}.xlsx',
                             mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        return jsonify(data)
    except (ValueError, PermissionError) as exc:
        return jsonify({'error': str(exc)}), 400 if isinstance(exc, ValueError) else 403


def _nit_cartera(value):
    base = _texto(value).split('-', 1)[0].strip().upper()
    base = re.sub(r'([.,]0+)$', '', base)
    return re.sub(r'[^0-9A-Z]', '', base)


def _estado_compromiso(registro, hoy=None):
    if not registro.fecha_compromiso:
        return 'sin_compromiso'
    if registro.compromiso_cumplido_at:
        return 'cumplido'
    dias = (registro.fecha_compromiso - (hoy or datetime.now(ZoneInfo('America/Bogota')).date())).days
    return 'vencido' if dias < 0 else 'proximo' if dias <= 3 else 'pendiente'


ESTADOS_GESTION_CARTERA = {'SIN_GESTION', 'NO_LOCALIZADO', 'EN_PROCESO', 'CON_COMPROMISO', 'CUMPLIDO', 'CUMPLIDO_PARCIALMENTE', 'REVISION_INTERNA', 'PENDIENTE_CORRECCION', 'VALIDADO', 'RECHAZADO', 'RECIBO_CAJA', 'PREJURIDICO'}
ESTADOS_VALIDACION_ANEXO_CARTERA = {'PENDIENTE', 'VALIDADO', 'RECHAZADO', 'PENDIENTE_POR_CONTABILIZAR', 'CONTABILIZADO'}
TIPOS_CHAT_CARTERA = {'AUTORIZACION_ARREGLO', 'SOLICITUD_INFO', 'GENERAL'}
ESTADOS_CHAT_CARTERA = {'ABIERTO', 'AUTORIZADO', 'RECHAZADO', 'CERRADO'}
FUENTE_TASA_USURA = 'https://www.larepublica.co/indicadores-economicos/bancos/tasa-de-usura'


def _serializar_tasa_mora(tasa):
    return {
        'id': tasa.id, 'anio': tasa.anio, 'mes': tasa.mes,
        'tasa_anual': float(tasa.tasa_anual), 'tasa_diaria': float(tasa.tasa_diaria),
        'tasa_anual_porcentaje': float(tasa.tasa_anual) * 100,
        'tasa_diaria_porcentaje': float(tasa.tasa_diaria) * 100,
        'fuente': tasa.fuente, 'observaciones': tasa.observaciones,
        'registrado_por': tasa.registrado_por,
        'created_at': tasa.created_at.isoformat() + 'Z',
    }


def _tasa_diaria_desde_anual(tasa_anual):
    return Decimal(str(math.pow(1 + float(tasa_anual), 1 / 365) - 1)).quantize(Decimal('0.00000000000001'))


def _calcular_mora_por_tramos(saldo, vencimiento, fecha_corte):
    """Calcula mora diaria aplicando la tasa del año/mes de cada tramo."""
    saldo = Decimal(str(saldo or 0))
    inicio = vencimiento + timedelta(days=1)
    if saldo <= 0 or inicio > fecha_corte:
        return Decimal('0.00'), []
    try:
        tasas = {(item.anio, item.mes): item for item in TasaInteresMora.query.filter(
            TasaInteresMora.anio.between(inicio.year, fecha_corte.year),
        ).all()}
    except SQLAlchemyError:
        # La cartera debe seguir siendo consultable aunque Railway aun no haya
        # aplicado la migracion de tasas; la mora queda en cero hasta cargarla.
        db.session.rollback()
        current_app.logger.exception('No fue posible consultar tasas de mora; se continua sin intereses.')
        tasas = {}
    interes = Decimal('0')
    faltantes = set()
    cursor = inicio
    while cursor <= fecha_corte:
        clave = (cursor.year, cursor.month)
        fin_mes = date(cursor.year + (1 if cursor.month == 12 else 0), 1 if cursor.month == 12 else cursor.month + 1, 1) - timedelta(days=1)
        fin_tramo = min(fin_mes, fecha_corte)
        tasa = tasas.get(clave)
        dias = (fin_tramo - cursor).days + 1
        if tasa is None:
            faltantes.add(f'{cursor.year}-{cursor.month:02d}')
        else:
            interes += saldo * Decimal(str(tasa.tasa_diaria)) * dias
        cursor = fin_tramo + timedelta(days=1)
    return interes.quantize(Decimal('0.01')), sorted(faltantes)


@contable_bp.route('/tasas-interes-mora', methods=['GET', 'POST', 'PATCH'])
@login_required
def tasas_interes_mora():
    try:
        _requiere_ventas()
        if not es_administrador():
            raise PermissionError('Solo un administrador puede mantener las tasas de interés.')
        if request.method == 'GET':
            anio = request.args.get('anio', type=int)
            query = TasaInteresMora.query
            if anio: query = query.filter_by(anio=anio)
            tasas = query.order_by(TasaInteresMora.anio.desc(), TasaInteresMora.mes.desc()).all()
            hoy = datetime.now(ZoneInfo('America/Bogota'))
            vigente = TasaInteresMora.query.filter_by(anio=hoy.year, mes=hoy.month).first()
            return jsonify({'tasas': [_serializar_tasa_mora(tasa) for tasa in tasas], 'vigente': _serializar_tasa_mora(vigente) if vigente else None, 'fuente_sugerida': FUENTE_TASA_USURA})

        datos = request.form if request.files else (request.get_json(silent=True) or {})
        archivo = request.files.get('archivo') if request.files else None
        importados = 0
        if archivo:
            libro = load_workbook(archivo, data_only=True)
            hoja = libro['anual'] if 'anual' in libro.sheetnames else libro.active
            for fila in hoja.iter_rows(min_row=2, values_only=True):
                mes = next((i for i in range(1, 13) if str(fila[0] or '').strip().lower() in [datetime(2020, i, 1).strftime('%B').lower(), ['enero','febrero','marzo','abril','mayo','junio','julio','agosto','septiembre','octubre','noviembre','diciembre'][i-1]]), None)
                if not mes: continue
                for columna in range(1, min(len(fila), 4)):
                    valor = fila[columna]
                    if not isinstance(valor, (int, float)) or valor <= 0: continue
                    tasa = TasaInteresMora.query.filter_by(anio=2023 + columna, mes=mes).first()
                    if tasa is None:
                        tasa = TasaInteresMora(anio=2023 + columna, mes=mes, registrado_por=current_user.nombre_completo)
                        db.session.add(tasa)
                    tasa.tasa_anual = Decimal(str(valor))
                    tasa.tasa_diaria = _tasa_diaria_desde_anual(tasa.tasa_anual)
                    tasa.fuente = 'Importación Excel: ' + (archivo.filename or 'archivo')
                    importados += 1
            db.session.commit()
            return jsonify({'importados': importados}), 201

        anio = int(datos.get('anio'))
        mes = int(datos.get('mes'))
        porcentaje = Decimal(str(datos.get('tasa_anual_porcentaje')))
        if anio < 2000 or not 1 <= mes <= 12 or porcentaje <= 0 or porcentaje >= 1000:
            raise ValueError('Año, mes y tasa anual no válidos.')
        tasa = TasaInteresMora.query.filter_by(anio=anio, mes=mes).first()
        if tasa is None:
            tasa = TasaInteresMora(anio=anio, mes=mes, registrado_por=current_user.nombre_completo)
            db.session.add(tasa)
        tasa.tasa_anual = porcentaje / 100
        tasa.tasa_diaria = _tasa_diaria_desde_anual(tasa.tasa_anual)
        tasa.fuente = _texto(datos.get('fuente')) or FUENTE_TASA_USURA
        tasa.observaciones = _texto(datos.get('observaciones')) or None
        db.session.commit()
        return jsonify({'tasa': _serializar_tasa_mora(tasa)}), 201
    except (ValueError, TypeError, InvalidOperation, PermissionError) as exc:
        db.session.rollback()
        return jsonify(error=str(exc)), 403 if isinstance(exc, PermissionError) else 400


def _serializar_seguimiento_cartera(registro):
    return {
        'id': registro.id,
        'seguimiento_anterior_id': registro.seguimiento_anterior_id,
        'identificacion': registro.identificacion,
        'estado_gestion': registro.estado_gestion,
        'comprobantes_pago': [{'id': a.id, 'nombre': a.nombre, 'tamano_bytes': a.tamano_bytes,
                              'registrado_por': a.usuario_nombre,
                              'estado_validacion': a.estado_validacion or 'PENDIENTE',
                              'validado_por': a.validado_por_nombre,
                              'validado_at': a.validado_at.isoformat() + 'Z' if a.validado_at else None,
                              'motivo_rechazo': a.motivo_rechazo,
                              'contabilizado_por': a.contabilizado_por_nombre,
                              'contabilizado_at': a.contabilizado_at.isoformat() + 'Z' if a.contabilizado_at else None,
                              'numero_recibo_caja': a.numero_recibo_caja,
                              'url': f'/api/contable/seguimiento-cartera/comprobantes/{a.id}'} for a in registro.comprobantes_pago],
        'estado_compromiso': _estado_compromiso(registro),
        'compromiso_cumplido_at': registro.compromiso_cumplido_at.isoformat() + 'Z' if registro.compromiso_cumplido_at else None,
        'compromiso_cumplido_por': registro.compromiso_cumplido_por,
        'fecha_gestion': registro.fecha_gestion.isoformat(),
        'medio': registro.medio,
        'contacto': registro.contacto,
        'observaciones': registro.observaciones,
        'fecha_compromiso': registro.fecha_compromiso.isoformat() if registro.fecha_compromiso else None,
        'valor_compromiso': float(registro.valor_compromiso) if registro.valor_compromiso is not None else None,
        'valor_pagado': float(registro.valor_pagado) if registro.valor_pagado is not None else None,
        'prejuridico_estado': registro.prejuridico_estado,
        'prejuridico_motivo': registro.prejuridico_motivo,
        'prejuridico_aprobado_por': registro.prejuridico_aprobado_por,
        'prejuridico_aprobado_at': registro.prejuridico_aprobado_at.isoformat() + 'Z' if registro.prejuridico_aprobado_at else None,
        'prejuridico_enviado_por': registro.prejuridico_enviado_por,
        'prejuridico_enviado_at': registro.prejuridico_enviado_at.isoformat() + 'Z' if registro.prejuridico_enviado_at else None,
        'prejuridico_destinatario': registro.prejuridico_destinatario,
        'prejuridico_referencia': registro.prejuridico_referencia,
        'prejuridico_generado_por': registro.prejuridico_generado_por,
        'prejuridico_generado_at': registro.prejuridico_generado_at.isoformat() + 'Z' if registro.prejuridico_generado_at else None,
        'prejuridico_documento_version': registro.prejuridico_documento_version,
        'prejuridico_documento_url': f'/api/contable/seguimiento-cartera/{registro.id}/prejuridico/documento',
        'proximo_seguimiento': registro.proximo_seguimiento.isoformat() if registro.proximo_seguimiento else None,
        'registrado_por': registro.usuario_nombre,
        'fecha_hora_gestion': (registro.fecha_hora_gestion or registro.created_at).isoformat(),
        'created_at': registro.created_at.isoformat() + 'Z',
    }


def _cliente_maestro_por_identificacion(identificacion_raw):
    clave = _nit_cartera(identificacion_raw)
    if not clave:
        return None
    for cliente in clientes_visibles().all():
        if _nit_cartera(cliente.nit) == clave:
            return cliente
    return None


def _vendedor_chat_visible(vendedor_id=None, cliente=None):
    if cliente is not None:
        vendedor_id = cliente.vendedor_id
    if vendedor_id in ('', None):
        vendedor_id = None
    if vendedor_id is None:
        vendedor = vendedor_actual()
        if vendedor:
            return vendedor
        raise PermissionError('Seleccione un vendedor para la conversacion.')
    vendedor = Vendedor.query.get(int(vendedor_id))
    if vendedor is None:
        raise ValueError('Seleccione un vendedor valido.')
    if not es_administrador():
        actual = vendedor_actual()
        if actual is None or actual.id != vendedor.id:
            raise PermissionError('No tienes acceso a este vendedor.')
    return vendedor


def _hilo_chat_visible(hilo_id):
    hilo = ChatCarteraHilo.query.get(hilo_id)
    if hilo is None:
        return None
    if es_administrador():
        return hilo
    actual = vendedor_actual()
    if actual is None or hilo.vendedor_id != actual.id:
        return None
    return hilo


def _serializar_chat_cartera(hilo, incluir_mensajes=True):
    mensajes = sorted(hilo.mensajes, key=lambda item: (item.created_at, item.id)) if incluir_mensajes else []
    return {
        'id': hilo.id,
        'tipo': hilo.tipo,
        'estado': hilo.estado,
        'asunto': hilo.asunto,
        'cliente_id': hilo.cliente_id,
        'identificacion': hilo.identificacion,
        'cliente_nombre': hilo.cliente_nombre,
        'seguimiento_id': hilo.seguimiento_id,
        'vendedor_id': hilo.vendedor_id,
        'vendedor_nombre': hilo.vendedor.nombre if hilo.vendedor else '',
        'creado_por': hilo.creado_por.nombre_completo if hilo.creado_por else '',
        'autorizado_por': hilo.autorizado_por.nombre_completo if hilo.autorizado_por else None,
        'autorizado_at': hilo.autorizado_at.isoformat() + 'Z' if hilo.autorizado_at else None,
        'cerrado_at': hilo.cerrado_at.isoformat() + 'Z' if hilo.cerrado_at else None,
        'created_at': hilo.created_at.isoformat() + 'Z',
        'updated_at': hilo.updated_at.isoformat() + 'Z',
        'mensajes': [{
            'id': mensaje.id,
            'remitente_id': mensaje.remitente_id,
            'remitente_nombre': mensaje.remitente_nombre,
            'mensaje': mensaje.mensaje,
            'decision': mensaje.decision,
            'created_at': mensaje.created_at.isoformat() + 'Z',
        } for mensaje in mensajes],
    }


def _clientes_agrupados_por_responsable(clientes):
    grupos = {}
    for cliente in clientes:
        clave = _nit_cartera(cliente.nit)
        responsable = _texto(cliente.responsable)
        if not clave or not responsable:
            continue
        grupo_clave = _normalizar(responsable)
        grupos.setdefault(grupo_clave, {
            'responsable': responsable,
            'telefono_responsable': cliente.telefono_responsable,
            'empresas': [],
        })['empresas'].append({
            'identificacion': clave,
            'cliente': cliente.razon_social,
            'vendedor': cliente.vendedor.nombre if cliente.vendedor else 'Sin asignar',
        })
    resultado = {}
    for grupo in grupos.values():
        grupo['empresas'].sort(key=lambda item: (_normalizar(item['cliente']), item['identificacion']))
        for empresa in grupo['empresas']:
            resultado[empresa['identificacion']] = grupo
    return resultado


@contable_bp.route('/chat-cartera', methods=['GET', 'POST'])
@login_required
def chat_cartera():
    try:
        _requiere_ventas()
        if request.method == 'GET':
            identificacion_raw = _texto(request.args.get('identificacion'))
            vendedor_id = request.args.get('vendedor_id', type=int)
            query = ChatCarteraHilo.query
            if identificacion_raw:
                clave = _nit_cartera(identificacion_raw)
                cliente = _cliente_maestro_por_identificacion(clave)
                if cliente is None:
                    # Puede existir cartera SIIGO sin ficha completa; el alcance se valida con movimientos visibles.
                    identificacion_normalizada = func.upper(func.regexp_replace(
                        func.split_part(SiigoMovimiento.identificacion, '-', 1),
                        '[^a-zA-Z0-9]',
                        '',
                        'g',
                    ))
                    existe = db.session.query(SiigoMovimiento.id).join(SiigoComprobante).filter(
                        _alcance_movimiento(),
                        identificacion_normalizada == clave,
                        SiigoComprobante.tipo_documento == 'FV',
                        SiigoMovimiento.codigo_contable == '13050501',
                    ).first()
                    if existe is None:
                        return jsonify(error='Cliente no encontrado en tu cartera.'), 404
                query = query.filter(ChatCarteraHilo.identificacion == clave)
            elif vendedor_id:
                vendedor = _vendedor_chat_visible(vendedor_id=vendedor_id)
                query = query.filter(ChatCarteraHilo.vendedor_id == vendedor.id, ChatCarteraHilo.identificacion.is_(None))
            else:
                if not es_administrador():
                    vendedor = _vendedor_chat_visible()
                    query = query.filter(ChatCarteraHilo.vendedor_id == vendedor.id)
            hilos = query.order_by(ChatCarteraHilo.updated_at.desc(), ChatCarteraHilo.id.desc()).limit(100).all()
            hilos = [hilo for hilo in hilos if _hilo_chat_visible(hilo.id) is not None]
            return jsonify({'hilos': [_serializar_chat_cartera(hilo) for hilo in hilos]})

        datos = request.get_json(silent=True) or {}
        tipo = _texto(datos.get('tipo')).upper() or 'GENERAL'
        if tipo not in TIPOS_CHAT_CARTERA:
            raise ValueError('Seleccione un tipo de conversacion valido.')
        asunto = _texto(datos.get('asunto'))
        if not asunto or len(asunto) > 200:
            raise ValueError('Indique un asunto de maximo 200 caracteres.')
        mensaje = _texto(datos.get('mensaje'))
        if not mensaje or len(mensaje) > 5000:
            raise ValueError('Escriba un mensaje de maximo 5000 caracteres.')

        identificacion_raw = _texto(datos.get('identificacion'))
        cliente = _cliente_maestro_por_identificacion(identificacion_raw) if identificacion_raw else None
        vendedor = _vendedor_chat_visible(datos.get('vendedor_id'), cliente)
        clave = _nit_cartera(identificacion_raw) if identificacion_raw else None
        seguimiento_id = datos.get('seguimiento_id')
        seguimiento = None
        if seguimiento_id not in (None, ''):
            seguimiento = SiigoSeguimientoCartera.query.filter_by(id=seguimiento_id, identificacion=clave).first()
            if seguimiento is None:
                raise ValueError('El seguimiento relacionado no pertenece a este cliente.')
        cliente_nombre = _texto(datos.get('cliente_nombre')) or (cliente.razon_social if cliente else None)
        hilo = ChatCarteraHilo(
            tipo=tipo,
            estado='ABIERTO',
            asunto=asunto,
            cliente_id=cliente.id if cliente else None,
            identificacion=clave,
            cliente_nombre=cliente_nombre,
            vendedor_id=vendedor.id,
            seguimiento_id=seguimiento.id if seguimiento else None,
            creado_por_id=current_user.id,
        )
        hilo.mensajes.append(ChatCarteraMensaje(
            remitente_id=current_user.id,
            remitente_nombre=current_user.nombre_completo,
            mensaje=mensaje,
        ))
        db.session.add(hilo)
        db.session.commit()
        return jsonify({'hilo': _serializar_chat_cartera(hilo)}), 201
    except (ValueError, PermissionError) as exc:
        db.session.rollback()
        return jsonify({'error': str(exc)}), 400 if isinstance(exc, ValueError) else 403


@contable_bp.route('/chat-cartera/<int:hilo_id>/mensajes', methods=['POST'])
@login_required
def responder_chat_cartera(hilo_id):
    try:
        _requiere_ventas()
        hilo = _hilo_chat_visible(hilo_id)
        if hilo is None:
            return jsonify(error='Conversacion no encontrada.'), 404
        datos = request.get_json(silent=True) or {}
        mensaje = _texto(datos.get('mensaje'))
        if not mensaje or len(mensaje) > 5000:
            raise ValueError('Escriba un mensaje de maximo 5000 caracteres.')
        decision = _texto(datos.get('decision')).upper()
        if decision:
            if not es_administrador():
                raise PermissionError('Solo un administrador puede registrar una decision.')
            if decision not in {'AUTORIZADO', 'RECHAZADO', 'CERRADO'}:
                raise ValueError('Seleccione una decision valida.')
            hilo.estado = decision
            if decision in {'AUTORIZADO', 'RECHAZADO'}:
                hilo.autorizado_por_id = current_user.id
                hilo.autorizado_at = datetime.utcnow()
            if decision == 'CERRADO':
                hilo.cerrado_at = datetime.utcnow()
        elif hilo.estado != 'ABIERTO':
            raise ValueError('Esta conversacion ya tiene decision registrada.')
        hilo.updated_at = datetime.utcnow()
        hilo.mensajes.append(ChatCarteraMensaje(
            remitente_id=current_user.id,
            remitente_nombre=current_user.nombre_completo,
            mensaje=mensaje,
            decision=decision or None,
        ))
        db.session.commit()
        return jsonify({'hilo': _serializar_chat_cartera(hilo)})
    except (ValueError, PermissionError) as exc:
        db.session.rollback()
        return jsonify({'error': str(exc)}), 400 if isinstance(exc, ValueError) else 403


@contable_bp.route('/seguimiento-cartera', methods=['GET', 'POST', 'PATCH'])
@login_required
def seguimiento_cartera():
    try:
        _requiere_ventas()
        datos = request.args if request.method == 'GET' else request.get_json(silent=True)
        if datos is None or not hasattr(datos, 'get'):
            raise ValueError('Debe enviar los datos del seguimiento.')
        identificacion = _texto(datos.get('identificacion'))
        clave = _nit_cartera(identificacion)
        if not clave or len(identificacion) > 50:
            raise ValueError('El cliente debe tener una identificación válida para registrar su seguimiento.')
        cliente = db.session.query(SiigoMovimiento.nombre_tercero).join(SiigoComprobante).filter(
            _alcance_movimiento(),
            SiigoMovimiento.identificacion == identificacion,
            SiigoComprobante.tipo_documento == 'FV',
            SiigoMovimiento.codigo_contable == '13050501',
        ).order_by(SiigoComprobante.fecha_elaboracion.desc(), SiigoMovimiento.id.desc()).first()
        if cliente is None:
            return jsonify({'error': 'No se encontró el cliente en la cartera SIIGO.'}), 404
        if request.method == 'PATCH':
            if type(datos.get('id')) is not int:
                raise ValueError('Indique el seguimiento del compromiso.')
            registro = SiigoSeguimientoCartera.query.filter_by(id=datos['id'], identificacion=clave).first()
            if registro is None:
                return jsonify({'error': 'Seguimiento no encontrado.'}), 404
            if not registro.fecha_compromiso:
                raise ValueError('Este seguimiento no tiene compromiso de pago.')
            raise ValueError('Los compromisos son inmodificables. Registre una nueva gestión con el resultado del pago.')
        if request.method == 'GET':
            registros = SiigoSeguimientoCartera.query.filter_by(identificacion=clave).order_by(
                SiigoSeguimientoCartera.fecha_gestion.desc(),
                SiigoSeguimientoCartera.fecha_hora_gestion.desc().nullslast(),
                SiigoSeguimientoCartera.created_at.desc(), SiigoSeguimientoCartera.id.desc(),
            ).all()
            return jsonify({'seguimientos': [_serializar_seguimiento_cartera(item) for item in registros]})

        hoy = datetime.now(ZoneInfo('America/Bogota')).date()
        fecha_gestion = _fecha(datos.get('fecha_gestion') or hoy)
        if fecha_gestion > hoy:
            raise ValueError('La fecha de gestión no puede ser futura.')
        medio_raw = datos.get('medio')
        medios = medio_raw if isinstance(medio_raw, list) else re.split(r'[,;]+', _texto(medio_raw))
        medios = [_texto(item).upper() for item in medios if _texto(item)]
        medios_validos = {'LLAMADA', 'WHATSAPP', 'CORREO', 'VISITA', 'OTRO'}
        if not medios or any(medio not in medios_validos for medio in medios):
            raise ValueError('Seleccione el medio de contacto.')
        medio = ', '.join(dict.fromkeys(medios))
        observaciones = _texto(datos.get('observaciones'))
        if not observaciones or len(observaciones) > 5000:
            raise ValueError('Describa la gestión realizada, con un máximo de 5000 caracteres.')
        contacto = _texto(datos.get('contacto'))
        if len(contacto) > 200:
            raise ValueError('El contacto no puede superar 200 caracteres.')
        estado_gestion = _texto(datos.get('estado_gestion')).upper()
        if estado_gestion not in ESTADOS_GESTION_CARTERA:
            raise ValueError('Seleccione el estado del seguimiento de cartera.')
        fechas = {}
        for campo in ('fecha_compromiso', 'proximo_seguimiento'):
            fechas[campo] = _fecha(datos[campo]) if datos.get(campo) else None
            if fechas[campo] and fechas[campo] < fecha_gestion:
                raise ValueError('El compromiso y el próximo seguimiento no pueden ser anteriores a la gestión.')
        if not fechas['proximo_seguimiento'] and estado_gestion not in {'CUMPLIDO', 'CUMPLIDO_PARCIALMENTE'}:
            raise ValueError('Indique la fecha del próximo seguimiento.')
        valor = None
        if datos.get('valor_compromiso') not in (None, ''):
            valor = _decimal(datos['valor_compromiso'])
            if not valor.is_finite() or valor <= 0 or valor >= Decimal('10000000000000000'):
                raise ValueError('El valor del compromiso debe ser positivo y menor a 10.000.000.000.000.000.')
            if valor != valor.quantize(Decimal('0.01')):
                raise ValueError('El valor del compromiso admite hasta dos decimales.')
            if not fechas['fecha_compromiso']:
                raise ValueError('Indique la fecha del compromiso de pago.')
        if estado_gestion == 'CON_COMPROMISO' and (not fechas['fecha_compromiso'] or valor is None):
            raise ValueError('Para el estado Con compromiso indique fecha y valor del compromiso.')
        anterior_id = datos.get('seguimiento_anterior_id')
        anterior = None
        if anterior_id not in (None, ''):
            anterior = SiigoSeguimientoCartera.query.filter_by(id=anterior_id, identificacion=clave).first()
            if anterior is None:
                raise ValueError('La gestión anterior no pertenece a este cliente.')
        valor_pagado = None
        if datos.get('valor_pagado') not in (None, ''):
            valor_pagado = _decimal(datos['valor_pagado'])
            if not valor_pagado.is_finite() or valor_pagado < 0:
                raise ValueError('El valor pagado no es válido.')
            if valor_pagado != valor_pagado.quantize(Decimal('0.01')):
                raise ValueError('El valor pagado admite hasta dos decimales.')
        if estado_gestion in {'CUMPLIDO', 'CUMPLIDO_PARCIALMENTE'} and anterior is None:
            raise ValueError('Relacione el resultado con el compromiso anterior.')
        if estado_gestion in {'CUMPLIDO', 'CUMPLIDO_PARCIALMENTE'} and valor_pagado is None:
            raise ValueError('Indique el valor pagado.')
        if estado_gestion == 'CUMPLIDO' and anterior is not None and anterior.valor_compromiso is not None and valor_pagado != anterior.valor_compromiso:
            raise ValueError('El valor pagado debe corresponder al valor total del compromiso.')
        if estado_gestion == 'CUMPLIDO_PARCIALMENTE' and anterior is not None and anterior.valor_compromiso is not None and valor_pagado >= anterior.valor_compromiso:
            raise ValueError('El pago parcial debe ser menor al valor del compromiso.')
        identificaciones = [clave]
        if datos.get('alcance') == 'grupo':
            solicitadas = {_nit_cartera(item) for item in (datos.get('identificaciones_grupo') or [])}
            solicitadas.discard('')
            clientes_maestro = _clientes_informe()
            grupos = _clientes_agrupados_por_responsable(clientes_maestro)
            grupo = grupos.get(clave)
            permitidas = {empresa['identificacion'] for empresa in grupo['empresas']} if grupo else {clave}
            identificaciones = sorted(solicitadas & permitidas)
            if clave not in identificaciones:
                identificaciones.insert(0, clave)
            if len(identificaciones) < 2:
                raise ValueError('El responsable no tiene otras empresas visibles para registrar un compromiso agrupado.')
        nombres_cliente = {
            _nit_cartera(row.identificacion): row.nombre_tercero
            for row in db.session.query(SiigoMovimiento.identificacion, func.max(SiigoMovimiento.nombre_tercero).label('nombre_tercero'))
            .join(SiigoComprobante)
            .filter(_alcance_movimiento(), SiigoMovimiento.identificacion.in_(identificaciones),
                    SiigoComprobante.tipo_documento == 'FV', SiigoMovimiento.codigo_contable == '13050501')
            .group_by(SiigoMovimiento.identificacion).all()
        }
        registros = []
        for identificacion_registro in identificaciones:
            registro = SiigoSeguimientoCartera(
                identificacion=identificacion_registro,
                cliente_nombre=nombres_cliente.get(identificacion_registro) or ('Sin nombre' if identificacion_registro == clave else identificacion_registro),
                fecha_gestion=fecha_gestion, fecha_hora_gestion=_fecha_hora_gestion(fecha_gestion),
                medio=medio, estado_gestion=estado_gestion, contacto=contacto or None,
                observaciones=observaciones, valor_compromiso=valor,
                valor_pagado=valor_pagado, seguimiento_anterior_id=anterior.id if anterior else None,
                prejuridico_estado='PENDIENTE_APROBACION' if estado_gestion == 'PREJURIDICO' else None,
                usuario_id=current_user.id, usuario_nombre=current_user.nombre_completo,
                **fechas,
            )
            registros.append(registro)
            db.session.add(registro)
        db.session.commit()
        return jsonify({
            'seguimiento': _serializar_seguimiento_cartera(registros[0]),
            'seguimientos': [_serializar_seguimiento_cartera(item) for item in registros],
        }), 201
    except (ValueError, PermissionError) as exc:
        db.session.rollback()
        return jsonify({'error': str(exc)}), 400 if isinstance(exc, ValueError) else 403


def _seguimiento_cartera_visible(seguimiento_id):
    _requiere_ventas()
    registro = db.session.get(SiigoSeguimientoCartera, seguimiento_id)
    if registro is None:
        return None
    if not es_administrador() and registro.identificacion not in {
        _nit_cartera(c.nit) for c in clientes_visibles() if c.nit
    }:
        return None
    return registro


@contable_bp.route('/seguimiento-cartera/alertas', methods=['GET'])
@login_required
def alertas_seguimiento_cartera():
    try:
        _requiere_ventas()
        if not es_administrador():
            raise PermissionError('Solo un administrador puede consultar la bandeja consolidada.')
        tipo = _texto(request.args.get('tipo')).upper() or 'OTROS'
        clientes = _clientes_informe().all()
        datos_cliente = {_nit_cartera(item.nit): item for item in clientes if getattr(item, 'nit', None)}
        registros = SiigoSeguimientoCartera.query.order_by(SiigoSeguimientoCartera.fecha_gestion.desc(), SiigoSeguimientoCartera.id.desc()).all()
        resultado = []
        for registro in registros:
            cliente = datos_cliente.get(registro.identificacion)
            anexos = list(registro.comprobantes_pago)
            if tipo == 'REVISION_INTERNA' and registro.estado_gestion != 'REVISION_INTERNA':
                continue
            if tipo == 'PENDIENTE_CONTABILIZAR' and not any((a.estado_validacion or '') in {'VALIDADO', 'PENDIENTE_POR_CONTABILIZAR'} for a in anexos):
                continue
            if tipo == 'OTROS' and (registro.estado_gestion == 'REVISION_INTERNA' or any((a.estado_validacion or '') in {'VALIDADO', 'PENDIENTE_POR_CONTABILIZAR'} for a in anexos)):
                continue
            if tipo.startswith('ESTADO_') and registro.estado_gestion != tipo[7:]:
                continue
            if tipo == 'PREJURIDICO_PENDIENTE' and not (registro.estado_gestion == 'PREJURIDICO' and registro.prejuridico_estado in {None, 'PENDIENTE_APROBACION'}):
                continue
            if tipo == 'PREJURIDICO_GENERAR' and registro.prejuridico_estado != 'PENDIENTE_ENVIO_ABOGADO':
                continue
            if tipo == 'PREJURIDICO_ENVIAR' and registro.prejuridico_estado != 'GENERADO_PENDIENTE_ENVIO':
                continue
            if tipo == 'PREJURIDICO_ENVIADOS' and registro.prejuridico_estado != 'ENVIADO_ABOGADO':
                continue
            if tipo == 'PREJURIDICO_DEVUELTOS' and registro.prejuridico_estado != 'DEVUELTO_VENDEDOR':
                continue
            if tipo == 'PREJURIDICO_ENVIO' and registro.prejuridico_estado != 'PENDIENTE_ENVIO_ABOGADO':
                continue
            if tipo == 'PREJURIDICO_DEVUELTO' and registro.prejuridico_estado != 'DEVUELTO_VENDEDOR':
                continue
            if tipo == 'OTROS' and registro.estado_gestion == 'PREJURIDICO':
                continue
            item = _serializar_seguimiento_cartera(registro)
            vendedor = getattr(cliente, 'vendedor', None) if cliente else None
            item.update({'vendedor': getattr(vendedor, 'nombre', None) or 'Sin vendedor', 'cliente': registro.cliente_nombre, 'anexos': len(anexos)})
            resultado.append(item)
        return jsonify({'tipo': tipo, 'seguimientos': resultado})
    except PermissionError as exc:
        return jsonify(error=str(exc)), 403


@contable_bp.route('/seguimiento-cartera/<int:seguimiento_id>/prejuridico', methods=['PATCH'])
@login_required
def gestionar_prejuridico_cartera(seguimiento_id):
    try:
        _requiere_ventas()
        if not es_administrador():
            raise PermissionError('Solo un administrador puede gestionar prejurídicos.')
        registro = _seguimiento_cartera_visible(seguimiento_id)
        config_abogado = ConfiguracionPrejuridico.query.first()
        abogado_nombre = (config_abogado.abogado_nombre if config_abogado else '') or 'ANA PATRICIA CUELLAR ESPAÑA'
        abogado_identificacion = (config_abogado.abogado_identificacion if config_abogado else '') or 'C.C. No. 55.151.062 de Neiva'
        abogado_tarjeta = (config_abogado.abogado_tarjeta_profesional if config_abogado else '') or 'T.P. No. 149.486 del C. S. de la J.'
        abogado_cargo = (config_abogado.abogado_cargo if config_abogado else '') or 'Abogada Especialista'
        firma_html = '<img class="firma-imagen" src="/api/contable/prejuridico/configuracion/firma" alt="Firma del abogado">' if config_abogado and config_abogado.firma_archivo else '<img class="firma-imagen" src="/static/prejuridico/firma_ana.png" alt="Firma de la abogada">'
        if registro is None or registro.estado_gestion != 'PREJURIDICO':
            return jsonify(error='Solicitud de prejurídico no encontrada.'), 404
        datos = request.get_json(silent=True) or {}
        accion = _texto(datos.get('accion')).upper()
        motivo = _texto(datos.get('motivo'))
        if accion == 'APROBAR':
            registro.prejuridico_estado = 'PENDIENTE_ENVIO_ABOGADO'
            registro.prejuridico_motivo = None
            registro.prejuridico_aprobado_por = current_user.nombre_completo
            registro.prejuridico_aprobado_at = datetime.utcnow()
        elif accion == 'DEVOLVER':
            if not motivo:
                raise ValueError('Indique el motivo de la devolución.')
            registro.prejuridico_estado = 'DEVUELTO_VENDEDOR'
            registro.prejuridico_motivo = motivo
        elif accion == 'ENVIAR_ABOGADO':
            if registro.prejuridico_estado not in {'PENDIENTE_ENVIO_ABOGADO', 'GENERADO_PENDIENTE_ENVIO'}:
                raise ValueError('El prejurídico debe estar aprobado antes de enviarlo.')
            destinatario = _texto(datos.get('destinatario'))
            referencia = _texto(datos.get('referencia'))
            if not destinatario:
                raise ValueError('Indique el abogado o destinatario.')
            registro.prejuridico_estado = 'ENVIADO_ABOGADO'
            registro.prejuridico_enviado_por = current_user.nombre_completo
            registro.prejuridico_enviado_at = datetime.utcnow()
            registro.prejuridico_destinatario = destinatario
            registro.prejuridico_referencia = referencia or None
        elif accion == 'GENERAR':
            if registro.prejuridico_estado != 'PENDIENTE_ENVIO_ABOGADO':
                raise ValueError('El prejurídico debe estar aprobado antes de generar el documento.')
            hoy = datetime.now(ZoneInfo('America/Bogota'))
            if TasaInteresMora.query.filter_by(anio=hoy.year, mes=hoy.month).first() is None:
                raise ValueError(f'No está registrada la tasa de interés de mora de {hoy.month:02d}/{hoy.year}. Actualícela desde Administrar tasas de interés.')
            registro.prejuridico_generado_por = current_user.nombre_completo
            registro.prejuridico_generado_at = datetime.utcnow()
            registro.prejuridico_documento_version = (registro.prejuridico_documento_version or 0) + 1
            registro.prejuridico_estado = 'GENERADO_PENDIENTE_ENVIO'
        else:
            raise ValueError('Acción de prejurídico no válida.')
        db.session.commit()
        return jsonify(seguimiento=_serializar_seguimiento_cartera(registro))
    except (ValueError, PermissionError) as exc:
        db.session.rollback()
        return jsonify(error=str(exc)), 403 if isinstance(exc, PermissionError) else 400


@contable_bp.route('/prejuridico/configuracion', methods=['GET', 'PATCH'])
@login_required
def configuracion_prejuridico():
    if not es_administrador():
        return jsonify({'error': 'Solo un administrador puede configurar el prejurídico.'}), 403
    config = ConfiguracionPrejuridico.query.first()
    if config is None:
        config = ConfiguracionPrejuridico()
        db.session.add(config)
    if request.method == 'PATCH':
        datos = request.form if request.form else (request.get_json(silent=True) or {})
        for campo in ('abogado_nombre', 'abogado_identificacion', 'abogado_tarjeta_profesional', 'abogado_cargo'):
            if campo in datos:
                setattr(config, campo, str(datos.get(campo) or '').strip())
        firma = request.files.get('firma')
        if firma and firma.filename:
            contenido = firma.read()
            if len(contenido) > 2 * 1024 * 1024 or firma.mimetype not in {'image/png', 'image/jpeg', 'image/webp'}:
                return jsonify({'error': 'La firma debe ser PNG, JPG o WebP y pesar máximo 2 MB.'}), 400
            config.firma_archivo, config.firma_mimetype, config.firma_nombre = contenido, firma.mimetype, secure_filename(firma.filename)
        db.session.commit()
    return jsonify({'abogado_nombre': config.abogado_nombre, 'abogado_identificacion': config.abogado_identificacion, 'abogado_tarjeta_profesional': config.abogado_tarjeta_profesional, 'abogado_cargo': config.abogado_cargo, 'tiene_firma': bool(config.firma_archivo), 'firma_nombre': config.firma_nombre})


@contable_bp.route('/prejuridico/configuracion/firma', methods=['GET'])
@login_required
def firma_configuracion_prejuridico():
    if not es_administrador():
        return jsonify({'error': 'No autorizado.'}), 403
    config = ConfiguracionPrejuridico.query.first()
    if not config or not config.firma_archivo:
        return current_app.response_class('Firma no configurada.', status=404, mimetype='text/plain')
    return current_app.response_class(config.firma_archivo, mimetype=config.firma_mimetype or 'image/png')


@contable_bp.route('/seguimiento-cartera/<int:seguimiento_id>/prejuridico/documento', methods=['GET'])
@login_required
def documento_prejuridico_cartera(seguimiento_id):
    """Entrega el prejurídico en formato imprimible, con resumen y anexos."""
    try:
        _requiere_ventas()
        if not es_administrador():
            raise PermissionError('Solo un administrador puede consultar documentos prejurídicos.')
        registro = _seguimiento_cartera_visible(seguimiento_id)
        config_abogado = ConfiguracionPrejuridico.query.first()
        abogado_nombre = (config_abogado.abogado_nombre if config_abogado else '') or 'ANA PATRICIA CUELLAR ESPAÑA'
        abogado_identificacion = (config_abogado.abogado_identificacion if config_abogado else '') or 'C.C. No. 55.151.062 de Neiva'
        abogado_tarjeta = (config_abogado.abogado_tarjeta_profesional if config_abogado else '') or 'T.P. No. 149.486 del C. S. de la J.'
        abogado_cargo = (config_abogado.abogado_cargo if config_abogado else '') or 'Abogada Especialista'
        firma_html = '<img class="firma-imagen" src="/api/contable/prejuridico/configuracion/firma" alt="Firma del abogado">' if config_abogado and config_abogado.firma_archivo else '<img class="firma-imagen" src="/static/prejuridico/firma_ana.png" alt="Firma de la abogada">'
        if registro is None or registro.estado_gestion != 'PREJURIDICO':
            return current_app.response_class('Solicitud de prejurídico no encontrada.', status=404, mimetype='text/plain')

        historial = SiigoSeguimientoCartera.query.filter_by(
            identificacion=registro.identificacion,
        ).order_by(
            SiigoSeguimientoCartera.fecha_gestion.asc(),
            SiigoSeguimientoCartera.fecha_hora_gestion.asc().nullslast(),
            SiigoSeguimientoCartera.id.asc(),
        ).all()
        anexos = [anexo for item in historial for anexo in item.comprobantes_pago]
        e = lambda value: escape(value or '')
        fecha_corte = datetime.now(ZoneInfo('America/Bogota')).strftime('%d/%m/%Y %H:%M')
        # El PDF usa la misma fuente de datos que Facturas vencidas, incluida
        # la liquidacion de intereses por tasa mensual.
        detalle_financiero = '<p>No fue posible cargar el detalle financiero.</p>'
        valor_obligacion = 0
        try:
            contexto_cartera = current_app.test_request_context(
                '/api/contable/cartera-dinamica',
                query_string={'informe': 'vencidas', 'cliente': registro.identificacion, 'estado_facturas': 'todos'},
            )
            contexto_cartera.push()
            try:
                respuesta = cartera_dinamica()
                respuesta = respuesta[0] if isinstance(respuesta, tuple) else respuesta
                datos_cartera = respuesta.get_json(silent=True) or {}
            finally:
                contexto_cartera.pop()
            cliente_cartera = next((item for item in datos_cartera.get('clientes', []) if _nit_cartera(item.get('identificacion')) == _nit_cartera(registro.identificacion)), None)
            facturas = (cliente_cartera or {}).get('facturas', [])
            valor_obligacion = float((cliente_cartera or {}).get('total_cliente', 0) or 0)
            filas_financieras = ''.join(
                '<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>${:,.2f}</td><td>${:,.2f}</td><td>${:,.2f}</td></tr>'.format(
                    e(f.get('referencia')), e(f.get('fecha_factura')), e(f.get('fecha_vencimiento')),
                    e(str(f.get('dias_vencido', 0))), float(f.get('saldo', 0)), float(f.get('interes_mora', 0)), float(f.get('total_con_mora', 0)),
                ) for f in facturas
            ) or '<tr><td colspan="7">No hay facturas pendientes.</td></tr>'
            detalle_financiero = '<h2>2. Facturas pendientes y liquidación de mora</h2><table><thead><tr><th>Factura</th><th>Fecha</th><th>Vencimiento</th><th>Días vencidos</th><th>Capital</th><th>Intereses</th><th>Total actualizado</th></tr></thead><tbody>{}</tbody></table><p><b>Total capital:</b> ${:,.2f} &nbsp; <b>Total vencido:</b> ${:,.2f} &nbsp; <b>Total actualizado:</b> ${:,.2f}</p>'.format(
                filas_financieras, float((cliente_cartera or {}).get('total_cliente', 0)), float((cliente_cartera or {}).get('total_vencido', 0)), sum(float(f.get('total_con_mora', 0)) for f in facturas),
            )
        except Exception:
            current_app.logger.exception('No fue posible incorporar la cartera al prejuridico.')
        filas_historial = ''.join(
            '<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>'.format(
                e(item.fecha_gestion.strftime('%d/%m/%Y')),
                e(item.medio), e(item.contacto), e(item.estado_gestion), e(item.observaciones),
            ) for item in historial
        ) or '<tr><td colspan="5">No hay seguimientos registrados.</td></tr>'
        filas_anexos = ''.join(
            '<li><a href="{}" target="_blank" rel="noopener">{}</a> · seguimiento del {} · {} KB</li>'.format(
                e(f'/api/contable/seguimiento-cartera/comprobantes/{anexo.id}'), e(anexo.nombre),
                e(anexo.seguimiento.fecha_gestion.strftime('%d/%m/%Y')), e(str(round(anexo.tamano_bytes / 1024))),
            ) for anexo in anexos
        ) or '<li>No se registraron soportes de archivo.</li>'
        html = '''<!doctype html><html lang="es"><head><meta charset="utf-8"><title>Prejurídico - {cliente}</title>
<style>body{{font-family:Arial,sans-serif;color:#222;max-width:980px;margin:32px auto;line-height:1.4}}h1{{font-size:22px;text-align:center}}h2{{font-size:17px;border-bottom:1px solid #aaa;padding-bottom:5px;margin-top:28px}}table{{border-collapse:collapse;width:100%;font-size:12px}}th,td{{border:1px solid #bbb;padding:7px;vertical-align:top}}th{{background:#eee}}.meta{{display:grid;grid-template-columns:1fr 1fr;gap:6px 30px;font-size:13px}}.nota{{background:#f4f6f8;padding:10px}}@media print{{body{{margin:12mm}}.no-print{{display:none}}}}</style></head><body>
<p class="no-print"><button onclick="window.print()">Imprimir / guardar como PDF</button></p><h1>DOCUMENTO PREJURÍDICO</h1>
<div class="meta"><div><b>Cliente:</b> {cliente}</div><div><b>Identificación:</b> {identificacion}</div><div><b>Versión:</b> {version}</div><div><b>Fecha de generación:</b> {fecha_corte}</div></div>
<h2>1. Resumen de gestión de cartera</h2><div class="nota"><b>Estado:</b> {estado}<br><b>Saldo / cartera:</b> Se adjunta el estado de cuenta disponible en el sistema.<br><b>Gestiones realizadas:</b> {cantidad}<br><b>Última gestión:</b> {ultima_fecha}<br><b>Resultado de la última gestión:</b> {ultima_nota}</div>
<h2>2. Historial de gestiones</h2><table><thead><tr><th>Fecha</th><th>Medio</th><th>Contacto</th><th>Estado</th><th>Gestión y acuerdos</th></tr></thead><tbody>{filas_historial}</tbody></table>
<h2>3. Anexos</h2><ol>{filas_anexos}</ol><p>Los anexos corresponden a los soportes cargados en el seguimiento de cartera y se consultan desde el sistema.</p>
</body></html>'''.format(cliente=e(registro.cliente_nombre), identificacion=e(registro.identificacion), version=e(str(registro.prejuridico_documento_version or 0)), fecha_corte=e(fecha_corte), estado=e(registro.prejuridico_estado or 'PENDIENTE'), cantidad=e(str(len(historial))), ultima_fecha=e(historial[-1].fecha_gestion.strftime('%d/%m/%Y') if historial else ''), ultima_nota=e(historial[-1].observaciones if historial else ''), filas_historial=filas_historial, filas_anexos=filas_anexos)
        html = html.replace('<h2>2. Historial de gestiones</h2>', detalle_financiero + '<h2>3. Historial de gestiones</h2>')
        html = html.replace('<h2>3. Anexos</h2>', '<h2>4. Anexos</h2>')
        # Presentación tipo carta, siguiendo el formato de referencia y
        # conservando el informe financiero, el historial y los anexos.
        html = '''<!doctype html><html lang="es"><head><meta charset="utf-8"><title>Prejurídico - {cliente}</title>
<style>@page{{size:A4;margin:14mm}}body{{font-family:Arial,sans-serif;color:#111;line-height:1.3;font-size:14px}}.carta{{border:1px solid #222;padding:28px 34px;min-height:265mm;box-sizing:border-box}}.fecha{{text-align:right}}.destinatario{{text-align:center;line-height:1.25}}h1{{font-size:22px;text-align:center;margin:18px 0}}h2{{font-size:16px;margin:22px 0 10px}}.centrado{{text-align:center}}table{{border-collapse:collapse;width:100%;font-size:10px}}th,td{{border:1px solid #222;padding:5px;vertical-align:top}}th{{text-align:center}}.nota{{border:1px solid #888;padding:9px;font-size:12px}}.pagina-2{{page-break-before:always}}.historial{{font-size:11px}}.firma{{margin-top:28px}}.pie{{text-align:center;font-weight:bold;font-style:italic;margin-top:35px}}.no-print{{margin:8px 0}}@media print{{.no-print{{display:none}}}}</style></head><body>
<p class="no-print"><button onclick="window.print()">Imprimir / guardar como PDF</button></p><section class="carta"><p class="fecha">Bogotá, D.C., {fecha_corte}</p><div class="destinatario">Señor(es):<br><b>{cliente}</b><br>Identificación: {identificacion}<br>Representante / contacto registrado en el sistema</div><p>Dirección y datos de notificación: los registrados en el sistema de cartera.</p><h1>ÚNICO AVISO</h1><p class="centrado"><b>ASUNTO:</b> COBRO PREJURÍDICO - REQUERIMIENTO EXTRAJUDICIAL DE PAGO</p><p><b>REFERENCIA:</b> Seguimiento de cartera No. {seguimiento_id} · Documento versión {version}</p><p>Cordial saludo,</p><p><b>ANA PATRICIA CUELLAR ESPAÑA</b>, identificada con C.C. No. 55.151.062 de Neiva y T.P. No. 149.486 del C. S. de la J., por medio del presente le informo que la empresa <b>PREVENTSALUD I.P.S. S.A.S.</b> me ha conferido poder especial, amplio y suficiente para llevar a cabo la presente actuación, en aras de obtener la recuperación y el pago total de la obligación en mora, incluidos intereses corrientes y moratorios, gastos procesales, honorarios de abogado y demás conceptos, por vía prejudicial o mediante la radicación del proceso judicial pertinente en su contra, con fundamento en el título valor (factura) suscrito en favor de la poderdante por valor de <b>$4.060.000 M/CTE.</b> Conforme a la siguiente liquidación:</p>{detalle_financiero}</section>
<section class="carta pagina-2"><p>El saldo y la liquidación corresponden a la información disponible a la fecha de generación. Se solicita verificar la obligación y realizar las aclaraciones o el pago correspondiente por los canales autorizados.</p><p>En caso de no recibirse respuesta o pago, la obligación podrá continuar con las gestiones de cobro que correspondan, de acuerdo con las políticas aplicables.</p><h2>Resumen de gestión</h2><div class="nota"><b>Estado:</b> {estado}<br><b>Gestiones realizadas:</b> {cantidad}<br><b>Última gestión:</b> {ultima_fecha}<br><b>Resultado:</b> {ultima_nota}<br><b>Fecha de generación:</b> {fecha_corte}</div><h2>Historial de gestiones</h2><table class="historial"><thead><tr><th>Fecha</th><th>Medio</th><th>Contacto</th><th>Estado</th><th>Gestión y acuerdos</th></tr></thead><tbody>{filas_historial}</tbody></table><h2>Anexos y soportes</h2><ol>{filas_anexos}</ol><p>Los anexos corresponden a los soportes cargados en el seguimiento de cartera y se consultan desde el sistema.</p><div class="firma">Atentamente,<br><br><b>ANA PATRICIA CUELLAR ESPAÑA</b><br>C.C. No. 55.151.062 de Neiva<br>T.P. No. 149.486 del C. S. de la J.<br>Abogada Especialista<br><br>Apoderada de PREVENTSALUD I.P.S. S.A.S.</div><p class="pie">Documento generado por el sistema de gestión de cartera<br>Estado: {estado}</p></section></body></html>'''.format(cliente=e(registro.cliente_nombre), identificacion=e(registro.identificacion), version=e(str(registro.prejuridico_documento_version or 0)), fecha_corte=e(fecha_corte), estado=e(registro.prejuridico_estado or 'PENDIENTE'), cantidad=e(str(len(historial))), ultima_fecha=e(historial[-1].fecha_gestion.strftime('%d/%m/%Y') if historial else ''), ultima_nota=e(historial[-1].observaciones if historial else ''), filas_historial=filas_historial, filas_anexos=filas_anexos, detalle_financiero=detalle_financiero, seguimiento_id=e(str(registro.id)))
        html = html.replace('</style>', '.marca-encabezado{display:block;width:150px;margin:0 auto 10px}.marca-pie{display:block;width:100%;margin-top:18px}.firma-imagen{display:block;max-width:220px;max-height:70px;margin:2px 0 0}.pagina-2{page-break-before:always;break-before:page}.carta{min-height:0;padding-top:27mm;padding-bottom:18mm;font-size:12px;line-height:1.18}.carta h1{font-size:18px;margin:10px 0}.carta h2{font-size:14px;margin:12px 0 6px}.carta table{font-size:8px}.carta th,.carta td{padding:3px}.historial{font-size:9px!important}.marca-encabezado{position:fixed;top:3mm;left:50%;transform:translateX(-50%);margin:0;z-index:10}.marca-pie{position:fixed;bottom:2mm;left:0;width:100%;margin:0;z-index:10}.pie{display:none}\n</style>')
        html = html.replace('<section class="carta">', '<section class="carta"><img class="marca-encabezado" src="/static/prejuridico/encabezado.png" alt="EspaÃ±a &amp; Betancur - Estudio JurÃ­dico">')
        html = html.replace('</section>', '<img class="marca-pie" src="/static/prejuridico/pie_de_pagina.png" alt="Datos de contacto del estudio jurÃ­dico"></section>')
        html = html.replace('ANA PATRICIA ESPAÃ‘A', e(abogado_nombre))
        html = html.replace('ANA PATRICIA CUELLAR ESPAÃ‘A', e(abogado_nombre))
        html = html.replace('55.151.062 de Neiva', e(abogado_identificacion))
        html = html.replace('$4.060.000 M/CTE.', '${:,.0f} M/CTE.'.format(valor_obligacion))
        html = html.replace('149.486 del C. S. de la J.', e(abogado_tarjeta))
        html = html.replace('Abogada Especialista', e(abogado_cargo))
        html = html.replace('C.C. No. C.C. No. ', 'C.C. No. ')
        html = html.replace('T.P. No. T.P. No. ', 'T.P. No. ')
        html = html.replace('<div class="firma">Atentamente,<br><br>', '<div class="firma">Atentamente,<br>{firma_html}<br>')
        respuesta = current_app.response_class(html.replace('{firma_html}', firma_html), mimetype='text/html')
        respuesta.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        respuesta.headers['Pragma'] = 'no-cache'
        return respuesta
    except PermissionError as exc:
        return current_app.response_class(str(exc), status=403, mimetype='text/plain')


@contable_bp.route('/seguimiento-cartera/<int:seguimiento_id>/comprobantes', methods=['POST'])
@login_required
def subir_comprobantes_cartera(seguimiento_id):
    try:
        registro = _seguimiento_cartera_visible(seguimiento_id)
        if registro is None:
            return jsonify(error='Seguimiento no encontrado.'), 404
        archivos = request.files.getlist('archivos')
        if not 1 <= len(archivos) <= 5:
            raise ValueError('Seleccione entre 1 y 5 comprobantes de pago.')
        for archivo in archivos:
            nombre = secure_filename(archivo.filename or '')
            contenido = archivo.read(10 * 1024 * 1024 + 1)
            if not nombre or len(nombre) > 255 or not contenido:
                raise ValueError('El comprobante debe tener nombre y contenido.')
            if len(contenido) > 10 * 1024 * 1024:
                raise ValueError('Cada comprobante puede pesar máximo 10 MB.')
            extension = nombre.rsplit('.', 1)[-1].lower()
            mime = None
            if extension == 'pdf' and contenido.startswith(b'%PDF-'):
                mime = 'application/pdf'
            elif extension in {'jpg', 'jpeg'} and contenido.startswith(b'\xff\xd8\xff'):
                mime = 'image/jpeg'
            elif extension == 'png' and contenido.startswith(b'\x89PNG\r\n\x1a\n'):
                mime = 'image/png'
            elif extension == 'webp' and contenido[:4] == b'RIFF' and contenido[8:12] == b'WEBP':
                mime = 'image/webp'
            if mime is None:
                raise ValueError('Use un comprobante PDF o una imagen JPG, PNG o WebP válida.')
            db.session.add(SiigoComprobantePago(seguimiento=registro, nombre=nombre,
                mime_type=mime, tamano_bytes=len(contenido), contenido=contenido,
                usuario_id=current_user.id, usuario_nombre=current_user.nombre_completo))
        registro.estado_gestion = 'REVISION_INTERNA'
        db.session.commit()
        return jsonify(seguimiento=_serializar_seguimiento_cartera(registro)), 201
    except (ValueError, PermissionError) as exc:
        db.session.rollback()
        return jsonify(error=str(exc)), 403 if isinstance(exc, PermissionError) else 400


@contable_bp.route('/seguimiento-cartera/comprobantes/<int:adjunto_id>', methods=['GET'])
@login_required
def ver_comprobante_cartera(adjunto_id):
    adjunto = db.session.get(SiigoComprobantePago, adjunto_id)
    if adjunto is None or _seguimiento_cartera_visible(adjunto.seguimiento_id) is None:
        return jsonify(error='Comprobante no encontrado.'), 404
    response = send_file(BytesIO(adjunto.contenido), mimetype=adjunto.mime_type,
                         download_name=adjunto.nombre, as_attachment=request.args.get('descargar') == '1',
                         max_age=0)
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Content-Security-Policy'] = "sandbox; default-src 'none'"
    return response


@contable_bp.route('/seguimiento-cartera/comprobantes/<int:adjunto_id>/validacion', methods=['PATCH'])
@login_required
def validar_comprobante_cartera(adjunto_id):
    try:
        _requiere_ventas()
        if not es_administrador():
            raise PermissionError('Solo un administrador puede validar anexos de cartera.')
        adjunto = db.session.get(SiigoComprobantePago, adjunto_id)
        if adjunto is None or _seguimiento_cartera_visible(adjunto.seguimiento_id) is None:
            return jsonify(error='Comprobante no encontrado.'), 404
        datos = request.get_json(silent=True) or {}
        estado = _texto(datos.get('estado_validacion')).upper()
        if estado not in {'PENDIENTE', 'VALIDADO', 'RECHAZADO'}:
            raise ValueError('Seleccione Pendiente, Validado o Rechazado.')
        motivo = _texto(datos.get('motivo_rechazo'))
        if estado == 'RECHAZADO' and not motivo:
            raise ValueError('Indique el motivo del rechazo.')
        adjunto.estado_validacion = estado
        adjunto.motivo_rechazo = motivo or None
        adjunto.validado_por_id = current_user.id if estado != 'PENDIENTE' else None
        adjunto.validado_por_nombre = current_user.nombre_completo if estado != 'PENDIENTE' else None
        adjunto.validado_at = datetime.utcnow() if estado != 'PENDIENTE' else None
        soportes = list(adjunto.seguimiento.comprobantes_pago)
        if estado == 'RECHAZADO':
            adjunto.seguimiento.estado_gestion = 'PENDIENTE_CORRECCION'
        elif soportes and all(item.estado_validacion == 'VALIDADO' for item in soportes):
            for soporte in soportes:
                soporte.estado_validacion = 'PENDIENTE_POR_CONTABILIZAR'
            adjunto.seguimiento.estado_gestion = 'VALIDADO'
        elif estado == 'PENDIENTE':
            adjunto.seguimiento.estado_gestion = 'REVISION_INTERNA'
        db.session.commit()
        return jsonify(seguimiento=_serializar_seguimiento_cartera(adjunto.seguimiento))
    except (ValueError, PermissionError) as exc:
        db.session.rollback()
        return jsonify(error=str(exc)), 403 if isinstance(exc, PermissionError) else 400


@contable_bp.route('/seguimiento-cartera/comprobantes/<int:adjunto_id>/contabilizacion', methods=['PATCH'])
@login_required
def contabilizar_comprobante_cartera(adjunto_id):
    try:
        _requiere_ventas()
        if not es_administrador():
            raise PermissionError('Solo un administrador puede contabilizar anexos de cartera.')
        adjunto = db.session.get(SiigoComprobantePago, adjunto_id)
        if adjunto is None or _seguimiento_cartera_visible(adjunto.seguimiento_id) is None:
            return jsonify(error='Comprobante no encontrado.'), 404
        if adjunto.estado_validacion not in {'PENDIENTE_POR_CONTABILIZAR', 'VALIDADO'}:
            raise ValueError('El anexo debe estar validado antes de contabilizarlo.')
        datos = request.get_json(silent=True) or {}
        recibo = _texto(datos.get('numero_recibo_caja'))
        if not recibo or len(recibo) > 100:
            raise ValueError('Indique el número del recibo de caja SIIGO.')
        adjunto.estado_validacion = 'CONTABILIZADO'
        adjunto.numero_recibo_caja = recibo
        adjunto.contabilizado_por_id = current_user.id
        adjunto.contabilizado_por_nombre = current_user.nombre_completo
        adjunto.contabilizado_at = datetime.utcnow()
        db.session.commit()
        return jsonify(seguimiento=_serializar_seguimiento_cartera(adjunto.seguimiento))
    except (ValueError, PermissionError) as exc:
        db.session.rollback()
        return jsonify(error=str(exc)), 403 if isinstance(exc, PermissionError) else 400


def _serializar_comprobante_recibido(registro):
    return {
        'id': registro.id,
        'identificacion': registro.identificacion,
        'cliente_nombre': registro.cliente_nombre,
        'paciente': registro.paciente,
        'valor': float(registro.valor),
        'facturas': registro.facturas or [],
        'nombre': registro.nombre,
        'tamano_bytes': registro.tamano_bytes,
        'registrado_por': registro.usuario_nombre,
        'estado_validacion': registro.estado_validacion or 'PENDIENTE',
        'validado_por': registro.validado_por_nombre,
        'validado_at': registro.validado_at.isoformat() + 'Z' if registro.validado_at else None,
        'created_at': registro.created_at.isoformat() + 'Z',
        'url': f'/api/contable/comprobantes-pago-recibidos/{registro.id}',
    }


@contable_bp.route('/comprobantes-pago-recibidos', methods=['GET', 'POST'])
@login_required
def comprobantes_pago_recibidos():
    try:
        _requiere_ventas()
        if request.method == 'GET':
            identificacion_raw = _texto(request.args.get('identificacion'))
            query = SiigoComprobantePagoRecibido.query
            if identificacion_raw:
                query = query.filter_by(identificacion=_nit_cartera(identificacion_raw))
            registros = query.order_by(SiigoComprobantePagoRecibido.created_at.desc(),
                                       SiigoComprobantePagoRecibido.id.desc()).limit(100).all()
            return jsonify({'comprobantes': [_serializar_comprobante_recibido(item) for item in registros]})

        identificacion_raw = _texto(request.form.get('identificacion'))
        clave = _nit_cartera(identificacion_raw)
        cliente_nombre = _texto(request.form.get('cliente_nombre'))
        paciente = _texto(request.form.get('paciente'))
        facturas = [_texto(item) for item in request.form.getlist('facturas') if _texto(item)]
        valor = _decimal(request.form.get('valor'))
        if not clave:
            raise ValueError('Seleccione la empresa del comprobante.')
        if not cliente_nombre:
            cliente_nombre = identificacion_raw
        if valor <= 0 or valor >= Decimal('10000000000000000'):
            raise ValueError('Indique un valor positivo para el comprobante.')
        if valor != valor.quantize(Decimal('0.01')):
            raise ValueError('El valor admite hasta dos decimales.')
        archivos = request.files.getlist('archivos')
        if not 1 <= len(archivos) <= 5:
            raise ValueError('Adjunte entre 1 y 5 comprobantes de pago.')
        registros = []
        for archivo in archivos:
            nombre, mime, tamano, contenido = _archivo_comprobante_pago(archivo)
            registro = SiigoComprobantePagoRecibido(
                identificacion=clave,
                cliente_nombre=cliente_nombre,
                paciente=paciente or None,
                valor=valor,
                facturas=facturas,
                nombre=nombre,
                mime_type=mime,
                tamano_bytes=tamano,
                contenido=contenido,
                usuario_id=current_user.id,
                usuario_nombre=current_user.nombre_completo,
            )
            db.session.add(registro)
            registros.append(registro)
        db.session.commit()
        return jsonify({'comprobantes': [_serializar_comprobante_recibido(item) for item in registros]}), 201
    except (ValueError, PermissionError) as exc:
        db.session.rollback()
        return jsonify(error=str(exc)), 403 if isinstance(exc, PermissionError) else 400


@contable_bp.route('/comprobantes-pago-recibidos/<int:comprobante_id>', methods=['GET'])
@login_required
def ver_comprobante_pago_recibido(comprobante_id):
    try:
        _requiere_ventas()
    except PermissionError as exc:
        return jsonify(error=str(exc)), 403
    registro = db.session.get(SiigoComprobantePagoRecibido, comprobante_id)
    if registro is None:
        return jsonify(error='Comprobante no encontrado.'), 404
    response = send_file(BytesIO(registro.contenido), mimetype=registro.mime_type,
                         download_name=registro.nombre, as_attachment=request.args.get('descargar') == '1',
                         max_age=0)
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Content-Security-Policy'] = "sandbox; default-src 'none'"
    return response


@contable_bp.route('/comprobantes-pago-recibidos/<int:comprobante_id>/validacion', methods=['PATCH'])
@login_required
def validar_comprobante_pago_recibido(comprobante_id):
    try:
        _requiere_ventas()
        if not es_administrador():
            raise PermissionError('Solo un administrador puede validar anexos de cartera.')
        registro = db.session.get(SiigoComprobantePagoRecibido, comprobante_id)
        if registro is None:
            return jsonify(error='Comprobante no encontrado.'), 404
        datos = request.get_json(silent=True) or {}
        estado = _texto(datos.get('estado_validacion')).upper()
        if estado not in ESTADOS_VALIDACION_ANEXO_CARTERA:
            raise ValueError('Seleccione Pendiente, Validado o Rechazado.')
        registro.estado_validacion = estado
        registro.validado_por_id = current_user.id if estado != 'PENDIENTE' else None
        registro.validado_por_nombre = current_user.nombre_completo if estado != 'PENDIENTE' else None
        registro.validado_at = datetime.utcnow() if estado != 'PENDIENTE' else None
        db.session.commit()
        return jsonify(comprobante=_serializar_comprobante_recibido(registro))
    except (ValueError, PermissionError) as exc:
        db.session.rollback()
        return jsonify(error=str(exc)), 403 if isinstance(exc, PermissionError) else 400


def _clientes_facturas_vencidas(cartera_clientes, vendedores, estado_facturas='todos'):
    if estado_facturas not in {'todos', 'vencidos', 'por_vencer'}:
        raise ValueError('Seleccione Todos, Solo vencidos o Por vencer.')
    resultado = []
    for cliente in cartera_clientes:
        movimientos_aplicados = []
        for factura_cliente in cliente['facturas']:
            for movimiento in factura_cliente.get('movimientos', []):
                comprobante = _texto(movimiento.get('comprobante'))
                if comprobante.startswith('FV-'):
                    continue
                valor = Decimal(str(movimiento.get('credito', 0))) - Decimal(str(movimiento.get('debito', 0)))
                if valor != 0:
                    movimientos_aplicados.append({
                        'recibo': comprobante,
                        'tipo': comprobante.split('-', 1)[0],
                        'fecha': movimiento.get('fecha'),
                        'factura': factura_cliente.get('referencia'),
                        'fecha_factura': factura_cliente.get('fecha_factura'),
                        'valor_factura': factura_cliente.get('facturado'),
                        'valor': valor,
                    })
        facturas = sorted(
            (factura for factura in cliente['facturas']
             if factura['saldo'] > 0
             and (estado_facturas == 'todos'
                  or (estado_facturas == 'vencidos' and factura['dias_vencido'] > 0)
                  or (estado_facturas == 'por_vencer' and factura['dias_vencido'] <= 0))),
            # La prioridad operativa es cobrar primero la factura más antigua,
            # tanto para vencidas como para las que aún están por vencer.
            key=lambda factura: (factura['fecha_factura'] or '', factura['referencia']),
        )
        if not facturas:
            continue
        resultado.append({
            'vendedor': vendedores.get(_nit_cartera(cliente['identificacion']), 'Sin vendedor asignado'),
            'identificacion': cliente['identificacion'],
            'cliente': cliente['cliente'],
            'cantidad_facturas': len(facturas),
            'total_cliente': sum((factura['saldo'] for factura in facturas), Decimal('0')),
            'total_vencido': sum((f['saldo'] for f in facturas if f['dias_vencido'] > 0), Decimal('0')),
            'facturas': facturas,
            'recibos_caja': sorted(movimientos_aplicados, key=lambda item: (item['fecha'] or '', item['recibo'] or '', item['factura'] or '')),
        })
    resultado.sort(key=lambda cliente: (
        -cliente['cantidad_facturas'],
        -cliente['facturas'][0]['dias_vencido'] if cliente['cantidad_facturas'] == 1 else 0,
        -cliente['total_vencido'],
        _normalizar(cliente['cliente']), cliente['identificacion'],
    ))
    return resultado


def _excel_facturas_vencidas(clientes, fecha_corte, movimientos_sin_asignar=None):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    cantidad = max((cliente['cantidad_facturas'] for cliente in clientes), default=0)
    if 4 + cantidad * 5 > 16384:
        raise ValueError('El detalle supera el límite de columnas de Excel; filtre por cliente.')
    libro = Workbook()
    hoja = libro.active
    hoja.title = 'Facturas vencidas'
    hoja.append([f'Facturas vencidas y por vencer al {fecha_corte.isoformat()}'])
    hoja.append(['Valor = débitos menos créditos de cartera vinculados a cada factura, de cualquier tipo de comprobante, a la fecha de corte. '
                 'Facturas con saldo mayor que cero según el filtro. Días negativos: por vencer; cero: vence hoy. '
                 'Orden: cantidad, luego total vencido; clientes con una factura: de mayor a menor días de vencimiento. '
                 'Sin vencimiento SIIGO se usa la fecha de factura. Vendedor actual de la ficha comercial.'])
    encabezados = ['Vendedor', 'Cliente', 'Cantidad', 'Valor total cliente']
    for indice in range(1, cantidad + 1):
        encabezados.extend([f'Nro factura {indice}', f'Fecha factura {indice}', f'Valor factura {indice}',
                            f'Dias {indice}', f'Saldo {indice}'])
    hoja.append(encabezados)
    for cliente in clientes:
        fila = [cliente['vendedor'], cliente['cliente'], cliente['cantidad_facturas'], cliente['total_cliente']]
        for factura in cliente['facturas']:
            fila.extend([factura['referencia'], factura['fecha_factura'], factura['facturado'],
                         factura['dias_vencido'], factura['saldo']])
        hoja.append(fila)
        for celda in hoja[hoja.max_row]:
            if isinstance(celda.value, str):
                celda.data_type = 's'
            if celda.column == 4 or (celda.column >= 7 and (celda.column - 7) % 5 in {0, 2}):
                celda.number_format = '#,##0.00'
    for celda in hoja[3]:
        celda.font = Font(bold=True, color='FFFFFF')
        celda.fill = PatternFill('solid', fgColor='245B45')
        hoja.column_dimensions[get_column_letter(celda.column)].width = 20
    hoja.column_dimensions['A'].width = 30
    hoja.column_dimensions['B'].width = 45
    hoja.freeze_panes = 'E4'
    hoja.auto_filter.ref = f'A3:{get_column_letter(len(encabezados))}{hoja.max_row}'
    cruces = libro.create_sheet('Cruces por factura')
    cruces.append(['Cliente', 'Factura', 'Comprobante', 'Secuencia', 'Fecha', 'Débito', 'Crédito'])
    for cliente in clientes:
        for factura in cliente['facturas']:
            for movimiento in factura.get('movimientos', []):
                cruces.append([cliente['cliente'], factura['referencia'], movimiento['comprobante'],
                               movimiento['secuencia'], movimiento['fecha'], movimiento['debito'], movimiento['credito']])
                for celda in cruces[cruces.max_row]:
                    if isinstance(celda.value, str):
                        celda.data_type = 's'
                for columna in (6, 7):
                    cruces.cell(cruces.max_row, columna).number_format = '#,##0.00'
    cruces.freeze_panes = 'C2'
    cruces.auto_filter.ref = cruces.dimensions
    for columna in 'ABCDEFG':
        cruces.column_dimensions[columna].width = 35 if columna == 'A' else 22
    if movimientos_sin_asignar:
        pendientes = libro.create_sheet('Por conciliar')
        pendientes.append(['Comprobante', 'Fecha', 'Identificación', 'Factura', 'Valor sin aplicar', 'Motivo'])
        for movimiento in movimientos_sin_asignar:
            pendientes.append([movimiento[clave] for clave in (
                'comprobante', 'fecha', 'identificacion', 'referencia', 'valor', 'motivo',
            )])
            for celda in pendientes[pendientes.max_row]:
                if isinstance(celda.value, str):
                    celda.data_type = 's'
            pendientes.cell(pendientes.max_row, 5).number_format = '#,##0.00'
        pendientes.freeze_panes = 'A2'
        pendientes.auto_filter.ref = pendientes.dimensions
        for columna in 'ABCDEF':
            pendientes.column_dimensions[columna].width = 28 if columna != 'F' else 50
    archivo = BytesIO()
    libro.save(archivo)
    libro.close()
    archivo.seek(0)
    return send_file(archivo, as_attachment=True,
                     download_name=f'facturas_vencidas_{fecha_corte.isoformat()}.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


def _excel_cartera_detallada(clientes, fecha_corte):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    libro = Workbook()
    hoja = libro.active
    hoja.title = 'Cartera detallada'
    hoja.append(['NIT', 'Cliente', 'Factura', 'Fecha factura', 'Valor pendiente', 'Días vencidos'])
    grupos = []
    for cliente in clientes:
        facturas = [factura for factura in cliente['facturas'] if Decimal(str(factura.get('saldo', 0))) > 0]
        cantidad_cliente = len(facturas)
        total_cliente = sum((Decimal(str(factura.get('saldo', 0))) for factura in facturas), Decimal('0'))
        grupos.append((cliente, facturas, cantidad_cliente, total_cliente))
    grupos.sort(key=lambda grupo: (-grupo[2], _normalizar(grupo[0]['cliente']), grupo[0]['identificacion']))
    filas_detalle = 0
    for cliente, facturas, cantidad_cliente, total_cliente in grupos:
        for factura in facturas:
            hoja.append([cliente['identificacion'], cliente['cliente'], factura['referencia'], factura['fecha_factura'], Decimal(str(factura['saldo'])), factura['dias_vencido']])
            filas_detalle += 1
        hoja.append(['', f"TOTAL {cliente['cliente']}", f'{cantidad_cliente} facturas vencidas', '', total_cliente, ''])
        hoja.append(['', '', f'Valor total facturas vencidas', '', total_cliente, ''])
        hoja.append([])
    for celda in hoja[1]:
        celda.font = Font(bold=True, color='FFFFFF')
        celda.fill = PatternFill('solid', fgColor='245B45')
    for columna, ancho in {'A': 18, 'B': 48, 'C': 22, 'D': 16, 'E': 18, 'F': 16}.items():
        hoja.column_dimensions[columna].width = ancho
    for fila in range(2, hoja.max_row + 1):
        hoja.cell(fila, 5).number_format = '#,##0.00'
    hoja.freeze_panes = 'A2'
    hoja.auto_filter.ref = f'A1:F{hoja.max_row}'
    archivo = BytesIO()
    libro.save(archivo)
    archivo.seek(0)
    return send_file(archivo, as_attachment=True, download_name=f'cartera_detallada_por_cliente_{fecha_corte.isoformat()}.xlsx', mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@contable_bp.route('/cartera-dinamica', methods=['GET'])
@login_required
def cartera_dinamica():
    try:
        _requiere_ventas()
        hoy_bogota = datetime.now(ZoneInfo('America/Bogota')).date()
        fecha_corte_default = date(hoy_bogota.year, 12, 31)
        fecha_corte = _fecha(request.args.get('fecha_corte') or fecha_corte_default.isoformat())
        fecha_dias = _fecha(request.args.get('fecha_dias')) if request.args.get('fecha_dias') else (
            hoy_bogota if request.args.get('informe') == 'vencidas' else fecha_corte
        )
        desde = _fecha(request.args.get('desde')) if request.args.get('desde') else None
        hasta = _fecha(request.args.get('hasta')) if request.args.get('hasta') else None
        cliente = _texto(request.args.get('cliente'))
        if request.args.get('informe') in {'vencidas', 'cartera_detallada'}:
            desde = None
            hasta = None
        if _normalizar(cliente) in {'todos', 'todos los clientes'}:
            cliente = ''
        if desde and hasta and desde > hasta:
            raise ValueError('La fecha inicial no puede ser posterior a la fecha final.')
        facturas = {}
        consulta_facturas = db.session.query(SiigoComprobante, SiigoMovimiento).join(SiigoMovimiento).filter(
            _alcance_movimiento(),
            SiigoComprobante.tipo_documento == 'FV',
            SiigoMovimiento.codigo_contable == '13050501',
            SiigoComprobante.fecha_elaboracion <= fecha_corte,
            SiigoMovimiento.debito != SiigoMovimiento.credito,
        )
        if desde:
            consulta_facturas = consulta_facturas.filter(SiigoComprobante.fecha_elaboracion >= desde)
        if hasta:
            consulta_facturas = consulta_facturas.filter(SiigoComprobante.fecha_elaboracion <= hasta)
        if cliente:
            like = f'%{cliente}%'
            nits_cliente = _coincidencias_cliente_cartera(cliente)
            identificacion_normalizada = func.upper(func.regexp_replace(
                func.split_part(func.coalesce(SiigoMovimiento.identificacion, ''), '-', 1),
                '[^a-zA-Z0-9]', '', 'g',
            ))
            condiciones_cliente = [
                SiigoMovimiento.identificacion.ilike(like),
                SiigoMovimiento.nombre_tercero.ilike(like),
            ]
            if nits_cliente:
                condiciones_cliente.append(identificacion_normalizada.in_(nits_cliente))
            consulta_facturas = consulta_facturas.filter(or_(
                *condiciones_cliente,
            ))
        lineas_factura = consulta_facturas.all()
        for comprobante, movimiento in lineas_factura:
            referencia = _referencia_movimiento(comprobante, movimiento)
            if not _es_base_factura(comprobante, referencia):
                continue
            referencia = referencia or f'FV-{comprobante.codigo_comprobante}-{comprobante.numero_comprobante}'
            item = facturas.setdefault(referencia, {
                'referencia': referencia,
                'cliente': movimiento.nombre_tercero or '',
                'identificacion': movimiento.identificacion or '',
                'fecha_factura': comprobante.fecha_elaboracion,
                'fecha_vencimiento': _fecha_vencimiento(movimiento.detalle),
                'valor_factura': Decimal('0'),
                'recaudado': Decimal('0'),
                'ajustes_ac': Decimal('0'),
                'notas_credito': Decimal('0'),
                'notas_debito': Decimal('0'),
                'otros_movimientos': Decimal('0'),
                'pagos': [],
                'cancelaciones': [],
                'movimientos': [],
            })
            item['valor_factura'] += movimiento.debito - movimiento.credito
            item['movimientos'].append(_movimiento_cartera(comprobante, movimiento))
            item['fecha_vencimiento'] = item['fecha_vencimiento'] or _fecha_vencimiento(movimiento.detalle)

        pagos_sin_factura = 0
        ajustes_ac_sin_factura = 0
        valor_ac_sin_factura = Decimal('0')
        notas_credito_sin_asignar = Decimal('0')
        notas_debito_sin_asignar = Decimal('0')
        otros_sin_asignar = Decimal('0')
        movimientos_sin_asignar = []
        creditos_sin_referencia = []
        for comprobante, movimiento, referencia, valor in _cancelaciones_cartera(fecha_corte):
            tipo = _tipo_cartera(comprobante.tipo_documento, comprobante.codigo_comprobante)
            item = facturas.get(referencia)
            if not _mismo_tercero_cartera(item, movimiento):
                if valor > 0 and not referencia and tipo == 'RC':
                    creditos_sin_referencia.append((comprobante, movimiento, tipo, valor))
                    continue
                if tipo == 'AC':
                    ajustes_ac_sin_factura += 1
                    valor_ac_sin_factura += valor
                elif tipo == 'NC':
                    notas_credito_sin_asignar += valor
                elif tipo == 'ND':
                    notas_debito_sin_asignar -= valor
                elif tipo == 'RC':
                    pagos_sin_factura += 1
                else:
                    otros_sin_asignar += valor
                movimientos_sin_asignar.append({
                    'comprobante': f'{comprobante.tipo_documento}-{comprobante.codigo_comprobante}-{comprobante.numero_comprobante}',
                    'fecha': comprobante.fecha_elaboracion.isoformat(),
                    'referencia': referencia,
                    'identificacion': movimiento.identificacion,
                    'valor': float(valor),
                    'motivo': 'Sin referencia única a factura' if not referencia else (
                        'Factura no incluida en la consulta' if item is None else 'El tercero no coincide'),
                })
                continue
            item[APLICACIONES_CARTERA.get(tipo, 'otros_movimientos')] += -valor if tipo == 'ND' else valor
            item['movimientos'].append(_movimiento_cartera(comprobante, movimiento))
            cancelacion = {'fecha': comprobante.fecha_elaboracion, 'valor': valor}
            item['cancelaciones'].append(cancelacion)
            if tipo == 'RC':
                item['pagos'].append(cancelacion)

        facturas_por_tercero = {}
        for item in facturas.values():
            clave = _nit_cartera(item['identificacion'])
            if clave:
                facturas_por_tercero.setdefault(clave, []).append(item)
        for items in facturas_por_tercero.values():
            items.sort(key=lambda item: (item['fecha_factura'], item['referencia']))

        def saldo_factura(item):
            return item['valor_factura'] - sum((movimiento['valor'] for movimiento in item['cancelaciones']), Decimal('0'))

        for comprobante, movimiento, tipo, valor in creditos_sin_referencia:
            restante = valor
            for item in facturas_por_tercero.get(_nit_cartera(movimiento.identificacion), []):
                saldo_abierto = saldo_factura(item)
                if saldo_abierto <= 0:
                    continue
                aplicado = min(restante, saldo_abierto)
                item[APLICACIONES_CARTERA.get(tipo, 'otros_movimientos')] += aplicado
                item['movimientos'].append(_movimiento_cartera(comprobante, movimiento))
                cancelacion = {'fecha': comprobante.fecha_elaboracion, 'valor': aplicado}
                item['cancelaciones'].append(cancelacion)
                if tipo == 'RC':
                    item['pagos'].append(cancelacion)
                restante -= aplicado
                if restante <= 0:
                    break
            if restante > 0:
                if tipo == 'AC':
                    ajustes_ac_sin_factura += 1
                    valor_ac_sin_factura += restante
                elif tipo == 'NC':
                    notas_credito_sin_asignar += restante
                elif tipo == 'RC':
                    pagos_sin_factura += 1
                else:
                    otros_sin_asignar += restante
                movimientos_sin_asignar.append({
                    'comprobante': f'{comprobante.tipo_documento}-{comprobante.codigo_comprobante}-{comprobante.numero_comprobante}',
                    'fecha': comprobante.fecha_elaboracion.isoformat(),
                    'referencia': None,
                    'identificacion': movimiento.identificacion,
                    'valor': float(restante),
                    'motivo': 'Saldo a favor sin facturas abiertas para aplicar',
                })

        periodos = {}
        cartera_por_cliente = {}
        pagos_completos = []
        for item in facturas.values():
            saldo = max(saldo_factura(item), Decimal('0'))
            vencimiento = item['fecha_vencimiento'] or item['fecha_factura']
            dias_vencido = (fecha_dias - vencimiento).days
            interes_mora, tasas_mora_faltantes = _calcular_mora_por_tramos(saldo, vencimiento, fecha_dias)
            periodo = item['fecha_factura'].strftime('%Y-%m')
            resumen = periodos.setdefault(periodo, {
                'periodo': periodo, 'facturado': Decimal('0'), 'recaudado': Decimal('0'), 'ajustes_ac': Decimal('0'), 'notas_credito': Decimal('0'), 'notas_debito': Decimal('0'), 'saldo': Decimal('0'),
                'otros_movimientos': Decimal('0'),
                'por_vencer': Decimal('0'), 'vencido_1_30': Decimal('0'), 'vencido_31_60': Decimal('0'),
                'vencido_61_90': Decimal('0'), 'vencido_91_mas': Decimal('0'), 'documentos': 0,
            })
            resumen['facturado'] += item['valor_factura']
            resumen['recaudado'] += item['recaudado']
            resumen['ajustes_ac'] += item['ajustes_ac']
            resumen['notas_credito'] += item['notas_credito']
            resumen['notas_debito'] += item['notas_debito']
            resumen['otros_movimientos'] += item['otros_movimientos']
            resumen['saldo'] += saldo
            resumen['documentos'] += 1
            if dias_vencido <= 0:
                resumen['por_vencer'] += saldo
            elif dias_vencido <= 30:
                resumen['vencido_1_30'] += saldo
            elif dias_vencido <= 60:
                resumen['vencido_31_60'] += saldo
            elif dias_vencido <= 90:
                resumen['vencido_61_90'] += saldo
            else:
                resumen['vencido_91_mas'] += saldo

            cliente_nombre = item['cliente'] or 'Sin nombre'
            cliente_clave = item['identificacion'] or _normalizar(cliente_nombre) or item['referencia']
            resumen_cliente = cartera_por_cliente.setdefault(cliente_clave, {
                'identificacion': item['identificacion'],
                'cliente': cliente_nombre,
                'facturado': Decimal('0'),
                'recaudado': Decimal('0'),
                'ajustes_ac': Decimal('0'),
                'notas_credito': Decimal('0'),
                'notas_debito': Decimal('0'),
                'otros_movimientos': Decimal('0'),
                'saldo': Decimal('0'),
                'por_vencer': Decimal('0'),
                'vencido_1_30': Decimal('0'),
                'vencido_31_60': Decimal('0'),
                'vencido_61_90': Decimal('0'),
                'vencido_91_mas': Decimal('0'),
                'intereses_mora': Decimal('0'),
                'total_con_mora': Decimal('0'),
                'facturas': [],
            })
            resumen_cliente['facturado'] += item['valor_factura']
            resumen_cliente['recaudado'] += item['recaudado']
            resumen_cliente['ajustes_ac'] += item['ajustes_ac']
            resumen_cliente['notas_credito'] += item['notas_credito']
            resumen_cliente['notas_debito'] += item['notas_debito']
            resumen_cliente['otros_movimientos'] += item['otros_movimientos']
            resumen_cliente['saldo'] += saldo
            resumen_cliente['intereses_mora'] += interes_mora
            resumen_cliente['total_con_mora'] += saldo + interes_mora
            if dias_vencido <= 0:
                resumen_cliente['por_vencer'] += saldo
            elif dias_vencido <= 30:
                resumen_cliente['vencido_1_30'] += saldo
            elif dias_vencido <= 60:
                resumen_cliente['vencido_31_60'] += saldo
            elif dias_vencido <= 90:
                resumen_cliente['vencido_61_90'] += saldo
            else:
                resumen_cliente['vencido_91_mas'] += saldo
            resumen_cliente['facturas'].append({
                'referencia': item['referencia'],
                'fecha_factura': item['fecha_factura'].isoformat(),
                'fecha_vencimiento': vencimiento.isoformat(),
                'facturado': item['valor_factura'],
                'recaudado': item['recaudado'],
                'ajustes_ac': item['ajustes_ac'],
                'notas_credito': item['notas_credito'],
                'notas_debito': item['notas_debito'],
                'otros_movimientos': item['otros_movimientos'],
                'saldo': saldo,
                'dias_vencido': dias_vencido,
                'interes_mora': interes_mora,
                'total_con_mora': saldo + interes_mora,
                'tasas_mora_faltantes': tasas_mora_faltantes,
                'movimientos': sorted(item['movimientos'], key=lambda mov: (mov['fecha'], mov['comprobante'], mov['secuencia'])),
            })

            if saldo == 0 and item['pagos']:
                fecha_pago_total = max(pago['fecha'] for pago in item['cancelaciones'])
                pagos_completos.append({
                    'referencia': item['referencia'], 'cliente': item['cliente'],
                    'identificacion': item['identificacion'],
                    'dias': (fecha_pago_total - item['fecha_factura']).days,
                    'fecha_pago': fecha_pago_total,
                })

        clientes_pagos = {}
        for pago in pagos_completos:
            cliente_pago = clientes_pagos.setdefault(pago['identificacion'] or pago['cliente'], {
                'cliente': pago['cliente'], 'pagos': [],
            })
            cliente_pago['pagos'].append(pago)
        analisis_pagos = []
        for cliente_pago in clientes_pagos.values():
            pagos = cliente_pago['pagos']
            rapido = min(pagos, key=lambda pago: pago['dias'])
            lento = max(pagos, key=lambda pago: pago['dias'])
            analisis_pagos.append({
                'cliente': cliente_pago['cliente'], 'facturas_pagadas': len(pagos),
                'promedio_dias': round(sum(pago['dias'] for pago in pagos) / len(pagos), 1),
                'mas_rapida': rapido['referencia'], 'dias_mas_rapida': rapido['dias'],
                'mas_lenta': lento['referencia'], 'dias_mas_lenta': lento['dias'],
            })
        analisis_pagos.sort(key=lambda item: item['promedio_dias'], reverse=True)

        totales = {
            'ventas': sum((item['facturado'] for item in periodos.values()), Decimal('0')),
            'recaudado': sum((item['recaudado'] for item in periodos.values()), Decimal('0')),
            'sin_recaudo': sum((item['saldo'] for item in cartera_por_cliente.values()), Decimal('0')),
            'cartera': sum((item['saldo'] for item in cartera_por_cliente.values()), Decimal('0')),
        }

        def serializar(items):
            return [{clave: (float(valor) if isinstance(valor, Decimal) else valor) for clave, valor in item.items()} for item in items]

        def serializar_cartera_clientes():
            resultado = []
            for cliente_cartera in sorted(cartera_por_cliente.values(), key=lambda item: item['saldo'], reverse=True):
                registro = {
                    clave: (float(valor) if isinstance(valor, Decimal) else valor)
                    for clave, valor in cliente_cartera.items()
                    if clave != 'facturas'
                }
                registro['facturas'] = serializar(sorted(
                    cliente_cartera['facturas'],
                    key=lambda item: (item['fecha_factura'], item['referencia']),
                ))
                resultado.append(registro)
            return resultado

        clientes_maestro_informe = _clientes_informe()
        vendedores_maestro = {identificacion(c.nit): c.vendedor.nombre if c.vendedor else 'Sin asignar' for c in clientes_maestro_informe if c.nit}
        for registro_cliente in cartera_por_cliente.values():
            registro_cliente['vendedor'] = vendedores_maestro.get(identificacion(registro_cliente['identificacion']), 'Sin asignar')

        if request.args.get('informe') in {'vencidas', 'cartera_detallada'}:
            vendedores_por_nit = {}
            for cliente_maestro in clientes_maestro_informe:
                clave = _nit_cartera(cliente_maestro.nit)
                if clave:
                    vendedores_por_nit.setdefault(clave, set()).add(cliente_maestro.vendedor.nombre if cliente_maestro.vendedor else 'Sin asignar')
            vendedores = {
                nit: next(iter(nombres)) if len(nombres) == 1 else 'Asignación por revisar'
                for nit, nombres in vendedores_por_nit.items()
            }
            estado_facturas = 'vencidos' if request.args.get('informe') == 'cartera_detallada' else (request.args.get('estado_facturas') or ('por_vencer' if request.args.get('solo_por_vencer') == '1' else 'todos'))
            clientes = _clientes_facturas_vencidas(cartera_por_cliente.values(), vendedores, estado_facturas)
            if request.args.get('informe') == 'cartera_detallada':
                if request.args.get('formato') == 'xlsx':
                    return _excel_cartera_detallada(clientes, fecha_corte)
                return jsonify({'fecha_corte': fecha_corte.isoformat(), 'clientes': [dict(cliente, total_cliente=float(cliente['total_cliente']), total_vencido=float(cliente['total_vencido']), facturas=serializar(cliente['facturas'])) for cliente in clientes]})
            tasas_mora_faltantes = sorted({periodo for cliente in clientes for factura in cliente['facturas'] for periodo in factura.get('tasas_mora_faltantes', [])})
            agrupaciones = _clientes_agrupados_por_responsable(clientes_maestro_informe)
            claves = {_nit_cartera(c['identificacion']) for c in clientes}
            seguimientos = {}
            if claves:
                for registro in SiigoSeguimientoCartera.query.filter(SiigoSeguimientoCartera.identificacion.in_(claves)).order_by(
                    SiigoSeguimientoCartera.identificacion,
                    SiigoSeguimientoCartera.fecha_gestion.desc(),
                    SiigoSeguimientoCartera.fecha_hora_gestion.desc().nullslast(),
                    SiigoSeguimientoCartera.created_at.desc(),
                    SiigoSeguimientoCartera.id.desc(),
                ).all():
                    seguimientos.setdefault(registro.identificacion, []).append(_serializar_seguimiento_cartera(registro))
            for cliente in clientes:
                cliente['seguimientos'] = seguimientos.get(_nit_cartera(cliente['identificacion']), [])
                cliente['agrupacion_responsable'] = agrupaciones.get(_nit_cartera(cliente['identificacion']))
            if request.args.get('formato') == 'xlsx':
                return _excel_facturas_vencidas(clientes, fecha_corte, movimientos_sin_asignar)
            return jsonify({
                'fecha_corte': fecha_corte.isoformat(),
                'fecha_dias': fecha_dias.isoformat(),
                'clientes': [dict(cliente, total_vencido=float(cliente['total_vencido']), total_cliente=float(cliente['total_cliente']),
                                  facturas=serializar(cliente['facturas'])) for cliente in clientes],
                'cantidad_clientes': len(clientes),
                'cantidad_facturas': sum(cliente['cantidad_facturas'] for cliente in clientes),
                'total_vencido': float(sum((cliente['total_vencido'] for cliente in clientes), Decimal('0'))),
                'notas_credito_sin_asignar': float(notas_credito_sin_asignar or 0),
                'notas_debito_sin_asignar': float(notas_debito_sin_asignar),
                'otros_sin_asignar': float(otros_sin_asignar),
                'movimientos_sin_asignar': movimientos_sin_asignar,
                'tasas_mora_faltantes': tasas_mora_faltantes,
                'pagos_sin_factura': pagos_sin_factura,
                'ajustes_ac_sin_factura': ajustes_ac_sin_factura,
            })

        data = {
            'fecha_corte': fecha_corte.isoformat(),
            'fecha_dias': fecha_dias.isoformat(),
            'desde': desde.isoformat() if desde else None,
            'hasta': hasta.isoformat() if hasta else None,
            'cliente': cliente or None,
            'periodos': serializar(sorted(periodos.values(), key=lambda item: item['periodo'])),
            'cartera_clientes': serializar_cartera_clientes(),
            'totales': {clave: float(valor) for clave, valor in totales.items()},
            'pagos_clientes': analisis_pagos,
            'pagos_sin_factura': pagos_sin_factura,
            'ajustes_ac_sin_factura': ajustes_ac_sin_factura,
            'valor_ac_sin_factura': float(valor_ac_sin_factura),
            'notas_credito_sin_asignar': float(notas_credito_sin_asignar or 0),
            'notas_debito_sin_asignar': float(notas_debito_sin_asignar),
            'otros_sin_asignar': float(otros_sin_asignar),
            'movimientos_sin_asignar': movimientos_sin_asignar,
            'facturas': len(facturas),
        }
        if request.args.get('formato') == 'xlsx':
            hojas = [
                ('Periodos', ['Periodo', 'Facturado', 'Recaudado', 'Ajustes AC', 'Notas credito', 'Notas debito',
                              'Otros cruces', 'Por vencer', '1 a 30', '31 a 60', '61 a 90', 'Mas de 90', 'Saldo'],
                 [[item['periodo'], item['facturado'], item['recaudado'], item['ajustes_ac'], item['notas_credito'],
                   item['notas_debito'], item['otros_movimientos'], item['por_vencer'], item['vencido_1_30'],
                   item['vencido_31_60'], item['vencido_61_90'], item['vencido_91_mas'], item['saldo']]
                  for item in data['periodos']]),
                ('Cartera clientes', ['Identificacion', 'Cliente', 'Vendedor', 'Facturado', 'Recaudado', 'Ajustes AC',
                                      'Notas credito', 'Notas debito', 'Otros cruces', 'Por vencer', '1 a 30',
                                      '31 a 60', '61 a 90', 'Mas de 90', 'Saldo'],
                 [[item['identificacion'], item['cliente'], item.get('vendedor', 'Sin asignar'), item['facturado'],
                   item['recaudado'], item['ajustes_ac'], item['notas_credito'], item['notas_debito'],
                   item['otros_movimientos'], item['por_vencer'], item['vencido_1_30'], item['vencido_31_60'],
                   item['vencido_61_90'], item['vencido_91_mas'], item['saldo']]
                  for item in data['cartera_clientes']]),
                ('Analisis pagos', ['Cliente', 'Facturas pagadas', 'Promedio dias', 'Mas rapida', 'Dias mas rapida',
                                    'Mas lenta', 'Dias mas lenta'],
                 [[item['cliente'], item['facturas_pagadas'], item['promedio_dias'], item['mas_rapida'],
                   item['dias_mas_rapida'], item['mas_lenta'], item['dias_mas_lenta']]
                  for item in data['pagos_clientes']]),
                ('Movimientos sin asignar', ['Comprobante', 'Fecha', 'Referencia', 'Identificacion', 'Valor', 'Motivo'],
                 [[item.get('comprobante'), item.get('fecha'), item.get('referencia'), item.get('identificacion'),
                   item.get('valor'), item.get('motivo')] for item in data['movimientos_sin_asignar']]),
            ]
            return _workbook_response(f'cartera_dinamica_{fecha_corte.isoformat()}.xlsx', hojas)
        return jsonify(data)
    except (ValueError, PermissionError) as exc:
        return jsonify({'error': str(exc)}), 400 if isinstance(exc, ValueError) else 403
