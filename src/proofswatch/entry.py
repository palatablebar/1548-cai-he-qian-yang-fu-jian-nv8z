from argparse import ArgumentParser
from functools import lru_cache
import json
from pathlib import Path
from flask import Blueprint, Flask, current_app, request, render_template
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge, UnsupportedMediaType

from .pipeline import DISPLAY, MODULES, execute, open_fixture, preview
from .swatch_rescan.baseline_handoff import baseline_correction_handoff, handoff_evidence

routes = Blueprint('proofswatch', __name__)
CACHE = lru_cache(maxsize=10)(preview)


def failure(message, status=422, code='INVALID_BATCH'):
    return {'code':code, 'message':message},status


def seating(quantity, mode):
    if type(quantity) is not int or not 1 <= quantity <= 60:
        raise ValueError('复核额度限 1 至 60 的整数')
    if mode not in ('balanced','focus'):
        raise ValueError('派单模式不可用')
    return quantity,mode


@routes.route('/')
def home():
    return render_template('desk.html',display=DISPLAY,modules=MODULES)


@routes.route('/handoff')
def handoff_page():
    return render_template('desk.html',display=DISPLAY,modules=MODULES)


@routes.route('/health')
def health():
    return dict(status='ok',service='proofswatch')


@routes.route('/api/proofswatch/overview')
def overview():
    return CACHE()


@routes.post('/api/proofswatch/run')
def run_case():
    try:
        request_data=request.get_json()
    except (BadRequest,UnsupportedMediaType):
        return failure('应采用 JSON 单据',400,'INVALID_JSON')
    if not isinstance(request_data,dict):
        return failure('请求体应为 JSON 对象')
    fields=set(request_data)
    allowed_fields={'capacity','strategy','records','as_of','previous','prior','old',
                    'executed','completed','execution_status','statuses','correction','handoff'}
    if fields-allowed_fields:
        return failure('包含不支持的字段')
    try:
        stock,method=seating(request_data.get('capacity',12),request_data.get('strategy','balanced'))
        if 'records' in fields:
            correction_kwargs = {key: request_data[key] for key in
                                 ('previous','prior','old','executed','completed','execution_status','statuses')
                                 if key in request_data}
            correction_payload = request_data.get('correction') or request_data.get('handoff')
            if isinstance(correction_payload, dict):
                for source_name, target in (('previous', 'previous'), ('old', 'old'),
                                            ('executed', 'executed'), ('completed', 'completed'),
                                            ('execution_status', 'execution_status'),
                                            ('statuses', 'statuses')):
                    if target not in correction_kwargs and correction_payload.get(source_name) is not None:
                        correction_kwargs[target] = correction_payload[source_name]
            return execute(request_data['records'],stock,method,
                           as_of=request_data.get('as_of',96), **correction_kwargs)
        if 'as_of' in fields:
            raise ValueError('调整截止日时需一并提交单据')
        return CACHE(stock,method)
    except ValueError as invalid:
        return failure(str(invalid))


@routes.route('/api/proofswatch/handoff', methods=('GET', 'POST'))
@routes.route('/api/proofswatch/baseline-handoff', methods=('GET', 'POST'))
@routes.route('/api/proofswatch/baseline-correction-handoff', methods=('GET', 'POST'))
@routes.route('/api/proofswatch/correction-handoff', methods=('GET', 'POST'))
def handoff_case():
    if request.method == 'GET':
        cached = CACHE()
        return {**cached['handoff'], 'evidence_rows': cached['handoff_rows']}
    try:
        request_data = request.get_json(silent=True)
        if not isinstance(request_data, dict):
            return failure('交接请求体应为 JSON 对象', 400, 'INVALID_JSON')
        old = (request_data.get('previous', request_data.get('old', request_data.get('before',
               request_data.get('prior', request_data.get('old_report'))))))
        new = (request_data.get('corrected', request_data.get('new', request_data.get('after',
               request_data.get('current', request_data.get('revised', request_data.get('new_report')))))))
        result = baseline_correction_handoff(
            old, new,
            executed=request_data.get('executed', request_data.get('completed')),
            execution_status=request_data.get('execution_status', request_data.get('statuses')),
            old_hold=request_data.get('old_hold', request_data.get('old_hold_list')),
            old_rescan=request_data.get('old_rescan', request_data.get('old_rescan_list')),
            new_hold=request_data.get('new_hold', request_data.get('new_hold_list')),
            new_rescan=request_data.get('new_rescan', request_data.get('new_rescan_list')),
            capacity=request_data.get('capacity'),
            next_capacity=request_data.get('next_capacity'),
        )
        result['evidence_rows'] = handoff_evidence(result)
        return dict(result)
    except (ValueError, TypeError) as invalid:
        return failure(str(invalid))


@routes.route('/api/proofswatch/stages/<stage>')
def phase(stage):
    known=dict((entry[0],i) for i,entry in enumerate(MODULES))
    if stage not in known:
        return failure('此处置阶段尚未登记',404,'UNKNOWN_STAGE')
    try:
        number=request.args.get('capacity','12')
        if not number.isascii() or not number.isdecimal() or len(number)>2:
            raise ValueError('复核额度写法不正确')
        result=CACHE(*seating(int(number),request.args.get('strategy','balanced')))
    except ValueError as invalid:
        return failure(str(invalid))
    return dict(result['sections'][known[stage]],run_id=result['run_id'])


def make_app():
    configured=Flask(__name__,static_folder='web/static',template_folder='web/templates')
    configured.config.update(MAX_CONTENT_LENGTH=1_500_000)
    configured.json.sort_keys=False
    configured.register_blueprint(routes)
    configured.register_error_handler(RequestEntityTooLarge,lambda _:failure('导入批次超过 1.5 MB',413,'PAYLOAD_TOO_LARGE'))
    return configured


app=make_app()


def main():
    parser=ArgumentParser(prog='proofswatch')
    commands=parser.add_subparsers(required=True,dest='operation')
    web=commands.add_parser('serve')
    web.add_argument('--port',type=int,default=8000)
    local=commands.add_parser('evaluate')
    local.add_argument('--capacity',type=int,default=12)
    local.add_argument('--strategy',choices=('balanced','focus'),default='balanced')
    local.add_argument('--input',type=Path)
    local.add_argument('--output',type=Path)
    handoff_parser=commands.add_parser('handoff')
    handoff_parser.add_argument('--previous','--old',dest='previous',type=Path,required=True)
    handoff_parser.add_argument('--current','--new','--corrected',dest='current',type=Path,required=True)
    handoff_parser.add_argument('--executed','--completed',dest='executed')
    handoff_parser.add_argument('--output',type=Path)
    action=parser.parse_args()
    if action.operation=='serve':
        from waitress import serve
        CACHE()
        serve(app,listen=f'0.0.0.0:{action.port}',threads=4)
    elif action.operation=='handoff':
        try:
            previous=json.loads(action.previous.read_text(encoding='utf-8'))
            current=json.loads(action.current.read_text(encoding='utf-8'))
            executed=action.executed
            if executed and Path(executed).exists():
                executed=json.loads(Path(executed).read_text(encoding='utf-8'))
            elif executed:
                executed=[item.strip() for item in executed.split(',') if item.strip()]
            result=baseline_correction_handoff(previous,current,executed=executed)
            result['evidence_rows']=handoff_evidence(result)
            text=json.dumps(result,ensure_ascii=False,allow_nan=False,indent=2)+'\n'
            if action.output is not None:
                action.output.write_text(text,encoding='utf-8')
            else:
                print(text,end='')
        except (ValueError,OSError) as failure:
            parser.error(str(failure))
    else:
        try:
            limits=seating(action.capacity,action.strategy)
            if action.input is not None:
                batch=open_fixture(action.input)
                result=execute(batch['records'],*limits,as_of=batch.get('as_of',96))
            else:
                result=CACHE(*limits)
            text=json.dumps(result,ensure_ascii=False,allow_nan=False,indent=2)+'\n'
            if action.output is not None:
                action.output.write_text(text,encoding='utf-8')
            else:
                print(text,end='')
        except (ValueError,OSError) as failure:
            parser.error(str(failure))


if __name__=='__main__':
    main()
