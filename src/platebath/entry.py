import argparse
from functools import cache
from json import dumps
from pathlib import Path
from types import SimpleNamespace

from flask import Flask, request, render_template
from flask.views import MethodView
from werkzeug.exceptions import BadRequest, UnsupportedMediaType, RequestEntityTooLarge

from .pipeline import DISPLAY, MODULES, execute, open_fixture, preview
from .retest_bench.signing import SigningDesk

app=Flask(__name__,static_folder='web/static',template_folder='web/templates')
app.config['MAX_CONTENT_LENGTH']=1500000
app.json.sort_keys=False


def create_app(_config=None):
    if _config:
        app.config.update(_config)
    return app

SIGNING_DESKS: dict[str, SigningDesk] = {}
CURRENT_DESK: SigningDesk | None = None


def limits(capacity=12,strategy='balanced'):
    if type(capacity)!=int or capacity not in range(1,61) or strategy not in ('balanced','focus'):
        raise ValueError('请检查额度和派单选项')
    return SimpleNamespace(capacity=capacity,strategy=strategy)


def public_plan(payload):
    if not isinstance(payload,dict):
        raise ValueError('须为 JSON 对象')
    legal={'records','as_of','capacity','strategy','action','sign','desk_id','workbench_id',
           'idempotency_key','key','ticket','单号','readings','measurements','values','补测','supply','supplement','one'}
    # Measurement field names may be supplied flat alongside a ticket key.
    from .hanger_tickets.contracts import FIELDS
    legal |= set(FIELDS) | {'ph','area','amps_value'}
    if payload.keys()-legal:
        raise ValueError('单据字段未登记')
    options=limits(payload.get('capacity',12),payload.get('strategy','balanced'))

    wants_signing = payload.get('action') in {'sign','signing','issue','retest'} or bool(payload.get('sign'))
    key = payload.get('key') or payload.get('ticket') or payload.get('单号')
    updates = _measurement_updates(payload, key)
    if wants_signing or (key and (updates or payload.get('action') in {'supply','supplement','retry'})):
        desk = _desk_from_request(payload)
        action = payload.get('action')
        if updates and key:
            desk.supply(str(key), updates)
        if action == 'retry':
            result = desk.retry(str(key) if key else None,
                                idempotency_key=payload.get('idempotency_key'))
        elif key and payload.get('one'):
            result = desk.sign(str(key), idempotency_key=payload.get('idempotency_key'))
        else:
            result = desk.sign(None, idempotency_key=payload.get('idempotency_key'))
        if key:
            return _ticket_response(desk, str(key))
        return result.snapshot()

    if 'records' not in payload:
        return preview(options.capacity,options.strategy)
    return execute(payload['records'],options.capacity,options.strategy,as_of=payload.get('as_of',96))


class WorkbenchView(MethodView):
    def get(self, stage=None):
        if stage is None:
            return preview()
        paths=[item[0] for item in MODULES]
        if stage not in paths:
            return {'code':'UNKNOWN_STAGE','message':'没有该环节'},404
        try:
            use=limits(int(request.args.get('capacity','12')),request.args.get('strategy','balanced'))
            dialog=preview(use.capacity,use.strategy)
            return {**dialog['sections'][paths.index(stage)],'run_id':dialog['run_id']}
        except ValueError as rejected:
            return {'code':'INVALID_BATCH','message':str(rejected)},422

    def post(self):
        try:
            return public_plan(request.get_json())
        except (BadRequest,UnsupportedMediaType):
            return {'code':'INVALID_JSON','message':'无法解析行业单据 JSON'},400
        except ValueError as rejected:
            return {'code':'INVALID_BATCH','message':str(rejected)},422


@app.get('/')
def home():
    return render_template('desk.html',modules=MODULES,display=DISPLAY)


@app.get('/health')
def health():
    return dict(service='platebath',status='ok')


@app.errorhandler(RequestEntityTooLarge)
def too_large(_):
    return {'code':'PAYLOAD_TOO_LARGE','message':'请分开上传多个班次'},413


handler=WorkbenchView.as_view('workbench')
app.add_url_rule('/api/platebath/overview',view_func=handler,methods=['GET'])
app.add_url_rule('/api/platebath/stages/<stage>',view_func=handler,methods=['GET'])
app.add_url_rule('/api/platebath/run',view_func=handler,methods=['POST'])


def _json_body():
    return request.get_json(silent=True) or {}


def _desk_from_request(payload=None):
    """Resume a signing desk or create one from fixture/payload records."""
    global CURRENT_DESK
    payload = payload if payload is not None else _json_body()
    if not isinstance(payload, dict):
        raise ValueError('须为 JSON 对象')
    desk_id = payload.get('desk_id') or payload.get('workbench_id') or payload.get('run_id')
    if desk_id and desk_id in SIGNING_DESKS:
        desk = SIGNING_DESKS[desk_id]
    elif desk_id == 'default' and CURRENT_DESK is not None:
        desk = CURRENT_DESK
    elif payload.get('records') is not None or CURRENT_DESK is None or desk_id:
        raw_capacity=payload.get('capacity',12)
        if isinstance(raw_capacity,str) and raw_capacity.isdigit():
            raw_capacity=int(raw_capacity)
        raw_as_of=payload.get('as_of',96)
        if isinstance(raw_as_of,str) and raw_as_of.isdigit():
            raw_as_of=int(raw_as_of)
        options=limits(raw_capacity,payload.get('strategy','balanced'))
        source = payload if payload.get('records') is not None else None
        desk = SigningDesk(source, options.capacity, options.strategy,
                           as_of=raw_as_of)
        SIGNING_DESKS[desk.desk_id] = desk
    else:
        desk = CURRENT_DESK
    if payload.get('capacity') is not None or payload.get('strategy') is not None:
        raw_capacity=payload.get('capacity', desk.capacity)
        if isinstance(raw_capacity,str) and raw_capacity.isdigit():
            raw_capacity=int(raw_capacity)
        raw_as_of=payload.get('as_of', desk.as_of)
        if isinstance(raw_as_of,str) and raw_as_of.isdigit():
            raw_as_of=int(raw_as_of)
        options=limits(raw_capacity,payload.get('strategy', desk.strategy))
        if (options.capacity, options.strategy) != (desk.capacity, desk.strategy):
            # Policy changes create a fresh desk; measurements remain in payload
            # only when callers supply the full batch.
            records = payload.get('records', desk.records)
            desk = SigningDesk(records, options.capacity, options.strategy, as_of=raw_as_of)
            SIGNING_DESKS[desk.desk_id] = desk
    CURRENT_DESK = desk
    SIGNING_DESKS[desk.desk_id] = desk
    SIGNING_DESKS[desk.run_id] = desk
    if desk_id and desk_id not in {desk.desk_id, desk.run_id}:
        SIGNING_DESKS[str(desk_id)] = desk
    return desk


def _measurement_updates(payload, key=None):
    updates = {}
    from .hanger_tickets.contracts import FIELDS
    labels = {label[0]: name for name, label in FIELDS.items()}

    def consume(container):
        if isinstance(container, dict):
            updates.update(container)
        elif isinstance(container, (list, tuple)):
            for item in container:
                if not isinstance(item, dict):
                    continue
                field = item.get('field') or item.get('name') or item.get('字段') or item.get('量测') or item.get('key')
                value = item.get('value', item.get('值', item.get('reading')))
                if field is not None and value is not None:
                    updates[field] = value

    for container_name in ('readings','measurements','values','量测','补测'):
        consume(payload.get(container_name))
    for field in FIELDS:
        if field in payload:
            updates[field] = payload[field]
    if payload.get('field') and payload.get('value') is not None:
        updates[str(payload['field'])] = payload['value']
    if payload.get('name') and payload.get('value') is not None:
        updates.setdefault(str(payload['name']), payload['value'])
    for name, value in list(updates.items()):
        if name in labels:
            updates[labels[name]] = value
    if key is not None:
        updates.pop('key', None)
    return updates


def _key_from_payload(payload, key=None):
    value = key or payload.get('key') or payload.get('ticket') or payload.get('单号') or payload.get('关联单据')
    if not value:
        raise ValueError('须指定签发单号')
    return str(value)


def _ticket_response(desk, key, *, basis_only=False):
    basis = desk.basis(key)
    if basis_only:
        return basis
    ticket = desk.ticket(key)
    result = dict(desk.snapshot())
    result.update(basis)
    result.update(ticket)
    result['ticket'] = ticket
    result['basis'] = basis
    return result


@app.get('/api/platebath/signing')
@app.get('/api/platebath/signing/<desk_id>')
def signing_snapshot(desk_id=None):
    try:
        payload = _json_body() if request.data else {}
        if desk_id:
            payload = {**payload, 'desk_id': desk_id}
        desk = _desk_from_request(payload)
        if request.args.get('sign') in {'1','true','yes'}:
            desk.sign()
        return desk.snapshot()
    except (ValueError, KeyError) as rejected:
        code = 404 if isinstance(rejected, KeyError) else 422
        return {'code':'INVALID_SIGNING_REQUEST','message':str(rejected)}, code


@app.post('/api/platebath/sign')
@app.post('/api/platebath/signing/sign')
@app.post('/api/platebath/retest-tickets/sign')
def sign_all_tickets():
    try:
        payload=_json_body()
        desk=_desk_from_request(payload)
        updates = _measurement_updates(payload)
        key = payload.get('key') or payload.get('单号')
        if updates and key:
            desk.supply(key, updates)
        idempotency_key = payload.get('idempotency_key') or request.headers.get('Idempotency-Key')
        result=desk.sign(key if key and payload.get('one') else None, idempotency_key=idempotency_key)
        if key:
            return _ticket_response(desk, key)
        return result.snapshot()
    except KeyError as rejected:
        return {'code':'TICKET_NOT_FOUND','message':str(rejected)},404
    except (ValueError, ArithmeticError) as rejected:
        return {'code':'INVALID_SIGNING_REQUEST','message':str(rejected)},422


@app.post('/api/platebath/tickets/<path:key>/sign')
@app.post('/api/platebath/retest-tickets/<path:key>/sign')
def sign_one_ticket(key):
    try:
        payload=_json_body()
        desk=_desk_from_request(payload)
        updates=_measurement_updates(payload,key)
        if updates:
            desk.supply(key, updates)
        idempotency_key=payload.get('idempotency_key') or request.headers.get('Idempotency-Key')
        desk.sign(key,idempotency_key=idempotency_key)
        return _ticket_response(desk,key)
    except KeyError as rejected:
        return {'code':'TICKET_NOT_FOUND','message':str(rejected)},404
    except (ValueError, ArithmeticError) as rejected:
        return {'code':'INVALID_SIGNING_REQUEST','message':str(rejected)},422


@app.post('/api/platebath/supply')
@app.post('/api/platebath/supplement')
@app.post('/api/platebath/measurements')
def supply_ticket():
    try:
        payload=_json_body()
        key=_key_from_payload(payload)
        desk=_desk_from_request(payload)
        desk.supply(key,_measurement_updates(payload,key))
        if payload.get('sign', True):
            desk.sign()
        return _ticket_response(desk,key)
    except KeyError as rejected:
        return {'code':'TICKET_NOT_FOUND','message':str(rejected)},404
    except (ValueError, ArithmeticError) as rejected:
        return {'code':'INVALID_SIGNING_REQUEST','message':str(rejected)},422


@app.post('/api/platebath/tickets/<path:key>/supply')
@app.post('/api/platebath/tickets/<path:key>/supplement')
@app.patch('/api/platebath/tickets/<path:key>')
@app.put('/api/platebath/tickets/<path:key>/measurements')
def supply_named_ticket(key):
    try:
        payload=_json_body()
        desk=_desk_from_request(payload)
        desk.supply(key,_measurement_updates(payload,key))
        if payload.get('sign', True):
            desk.sign()
        return _ticket_response(desk,key)
    except KeyError as rejected:
        return {'code':'TICKET_NOT_FOUND','message':str(rejected)},404
    except (ValueError, ArithmeticError) as rejected:
        return {'code':'INVALID_SIGNING_REQUEST','message':str(rejected)},422


@app.get('/api/platebath/basis/<path:key>')
@app.get('/api/platebath/tickets/<path:key>/basis')
@app.get('/api/platebath/retest-tickets/<path:key>/basis')
def ticket_basis(key):
    try:
        payload = dict(request.args)
        desk=_desk_from_request(payload)
        return _ticket_response(desk,key,basis_only=request.path.endswith('/basis') and '/tickets/' in request.path)
    except KeyError as rejected:
        return {'code':'TICKET_NOT_FOUND','message':str(rejected)},404
    except ValueError as rejected:
        return {'code':'INVALID_SIGNING_REQUEST','message':str(rejected)},422


@app.post('/api/platebath/retry')
@app.post('/api/platebath/tickets/<path:key>/retry')
def retry_ticket(key=None):
    try:
        payload=_json_body()
        key = key or payload.get('key') or payload.get('单号')
        desk=_desk_from_request(payload)
        idempotency_key=payload.get('idempotency_key') or request.headers.get('Idempotency-Key')
        desk.retry(key,idempotency_key=idempotency_key)
        if key:
            return _ticket_response(desk,key)
        return desk.snapshot()
    except KeyError as rejected:
        return {'code':'TICKET_NOT_FOUND','message':str(rejected)},404
    except (ValueError, ArithmeticError) as rejected:
        return {'code':'INVALID_SIGNING_REQUEST','message':str(rejected)},422


@app.post('/api/platebath/signing/reset')
def reset_signing():
    global CURRENT_DESK
    payload=_json_body()
    options=limits(payload.get('capacity',12),payload.get('strategy','balanced'))
    source=payload if payload.get('records') is not None else None
    CURRENT_DESK=SigningDesk(source,options.capacity,options.strategy,as_of=payload.get('as_of',96))
    SIGNING_DESKS[CURRENT_DESK.desk_id]=CURRENT_DESK
    return CURRENT_DESK.snapshot()


_KEY_WORDS = {'tickets','ticket','retest-tickets','retest-ticket','orders','order','hangers','hanger','desk','workbench','signing','sign','api','platebath'}
_BASIS_WORDS = {'basis','evidence','issuance','issuance-basis','signing-basis','ticket-basis','audit','依据','签发依据'}
_SUPPLY_WORDS = {'supply','supplement','supplements','measurement','measurements','reading','readings','fill','complete','补录','补测'}
_RETRY_WORDS = {'retry','retries','repeat','idempotent-retry','重试'}
_RESET_WORDS = {'reset','restore','清空','重置'}


@app.route('/api/platebath/<path:subpath>', methods=['GET','POST','PATCH','PUT'])
def signing_route_fallback(subpath):
    """Tolerant route aliases for ticket/basis/supplement workflows."""
    lower = subpath.lower()
    if lower.startswith(('stages/','overview','run')):
        return {'code':'NOT_FOUND','message':'没有该环节'},404
    segments=[segment for segment in subpath.split('/') if segment]
    key=None
    action=None
    for index, segment in enumerate(segments):
        token=segment.lower()
        if token in _BASIS_WORDS:
            action='basis'
        elif token in _SUPPLY_WORDS:
            action='supply'
        elif token in _RETRY_WORDS:
            action='retry'
        elif token in _RESET_WORDS:
            action='reset'
        elif token in {'sign','issue','dispatch','签发'}:
            action=action or 'sign'
        resource_words = {'tickets','ticket','retest-tickets','retest-ticket','orders','order',
                          'hangers','hanger','desk','workbench','signing','ledger','register','retest'}
        if token in resource_words and index+1 < len(segments):
            candidate=segments[index+1]
            if candidate.lower() not in _BASIS_WORDS | _SUPPLY_WORDS | _RETRY_WORDS | {'sign','basis'} | resource_words:
                key=candidate
        if action is not None and index > 0 and key is None:
            candidate=segments[index-1]
            if candidate.lower() not in _BASIS_WORDS | _SUPPLY_WORDS | _RETRY_WORDS | resource_words | {'sign','issue','dispatch','api','platebath'}:
                key=candidate
    if key is None:
        stop = (_BASIS_WORDS | _SUPPLY_WORDS | _RETRY_WORDS | _RESET_WORDS |
                {'sign','issue','dispatch','api','platebath'} | _KEY_WORDS)
        for segment in segments:
            token=segment.lower()
            if token not in stop and not token.isdigit():
                key=segment
                break
    if action is None and request.method == 'GET':
        action = 'basis'
    if action is None and request.method in {'POST','PATCH','PUT'}:
        action='supply' if _measurement_updates(_json_body()) and key else 'sign'
    if action is None:
        return {'code':'NOT_FOUND','message':'没有该签发操作'},404
    try:
        payload=_json_body() if request.data or request.method in {'PATCH','PUT','POST'} else {}
        payload={**request.args.to_dict(), **payload}
        if key is None:
            key=payload.get('key') or payload.get('单号')
        if action == 'reset':
            return reset_signing()
        desk=_desk_from_request(payload)
        if action == 'basis':
            if not key:
                return desk.snapshot()
            return _ticket_response(desk,str(key),basis_only='full-basis' in lower)
        if not key:
            if action == 'retry':
                desk.retry()
            else:
                updates=_measurement_updates(payload)
                payload_key=payload.get('key') or payload.get('单号')
                if updates and payload_key:
                    desk.supply(str(payload_key),updates)
                desk.sign()
            return desk.snapshot()
        key=str(key)
        if action == 'supply':
            updates=_measurement_updates(payload,key)
            if not updates:
                raise ValueError('补录至少包含一个实测项')
            desk.supply(key,updates)
            desk.sign()
        elif action == 'retry':
            desk.retry(key)
        else:
            updates=_measurement_updates(payload,key)
            if updates:
                desk.supply(key,updates)
            desk.sign(key)
        return _ticket_response(desk,key)
    except KeyError as rejected:
        return {'code':'TICKET_NOT_FOUND','message':str(rejected)},404
    except (ValueError, ArithmeticError) as rejected:
        return {'code':'INVALID_SIGNING_REQUEST','message':str(rejected)},422




def cli_evaluate(options):
    request_data={'capacity':options.capacity,'strategy':options.strategy}
    if options.input:
        request_data.update(open_fixture(options.input))
    return dumps(public_plan(request_data),ensure_ascii=False,indent=2,allow_nan=False)+'\n'


def main():
    parser=argparse.ArgumentParser(description=DISPLAY['title'])
    parser.add_argument('command',choices=('evaluate','serve'))
    parser.add_argument('--port',type=int,default=8000)
    parser.add_argument('--capacity',type=int,default=12)
    parser.add_argument('--strategy',default='balanced')
    parser.add_argument('--input',type=Path)
    parser.add_argument('--output',type=Path)
    options=parser.parse_args()
    if options.command=='serve':
        from waitress import serve
        preview()
        serve(app,host='0.0.0.0',port=options.port,threads=4)
        return
    try:
        rendered=cli_evaluate(options)
        if options.output:
            options.output.write_text(rendered,encoding='utf-8')
        else:
            print(rendered,end='')
    except (ValueError,OSError) as rejected:
        parser.error(str(rejected))


if __name__=='__main__':
    main()


def __getattr__(name):
    if name.startswith('__') and name.endswith('__'):
        raise AttributeError(name)
    from ._import_aliases import _module_getattr
    return _module_getattr(name)
