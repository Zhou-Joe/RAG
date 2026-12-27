from __future__ import annotations

"""向模型提供必填配置结构，避免把浏览器动作误当完整连接器。"""

def calculation_schema():
    from .connector_calculations import ARITY
    return {'type':'object','required':['op'],'description':'可嵌套业务计算。args是字段引用{"field":"路径"}、常量或嵌套表达式。计算值不要从网页CSS提取。',
        'properties':{'op':{'type':'string','enum':list(ARITY)},'args':{'type':'array','maxItems':20,'items':{},'description':'例如count: [{"field":"show_times"}]；multiply: [{"field":"qty"},{"field":"price"}]；if: [条件,真值,假值]。'},
            'start':{'type':'string'},'end':{'type':'string'},'format':{'type':'string','enum':['hhmm','iso8601','unix_seconds','unix_millis']},'unit':{'type':'string','enum':['seconds','minutes','hours','days']},
            'pattern':{'type':'string'},'group':{'type':'integer','minimum':0,'maximum':8},'separator':{'type':'string'},'distinct':{'type':'boolean'},'digits':{'type':'integer','minimum':0,'maximum':8},
            'path':{'type':'string','description':'仅group_by：每条子记录的分组路径。'},'aggregate':{'type':'object','description':'在每组数组上执行的嵌套表达式；{"field":""}指当前组数组。'},'part':{'type':'string','enum':['date','year','month','day','weekday','hour']}}}


def digest_chart_schema():
    """A declarative data binding; render code and values remain server-owned."""
    return {'type': 'array', 'maxItems': 8,
        'description': 'Optional field-bound visualizations. Omit for an automatic overview: one numeric result uses a value card, otherwise four chart views. [] disables visualizations. Never supply raw data, code, HTML, URLs or callbacks.',
        'items': {'type': 'object', 'required': ['title', 'type', 'x', 'series'], 'additionalProperties': False,
            'properties': {
                'title': {'type': 'string', 'maxLength': 120},
                'type': {'type': 'string', 'enum': ['metric', 'line', 'bar', 'pie', 'combo', 'area', 'scatter', 'doughnut']},
                'x': {'anyOf': [{'type': 'string'}, {'type': 'null'}],
                    'description': 'Actual final report output column, or null for source row order. Metric value cards require null and aggregate the entire final result.'},
                'series': {'type': 'array', 'minItems': 1, 'maxItems': 6,
                    'description': 'Use exactly one series for metric/pie/doughnut. Metric displays one title and highlighted aggregate value, without grouping. Combo needs bar and line series. Values are calculated over all selected rows.',
                    'items': {'type': 'object', 'required': ['aggregate'], 'additionalProperties': False,
                        'properties': {
                            'field': {'type': 'string', 'description': 'Actual final report output column; omit only for row-count aggregate.'},
                            'aggregate': {'type': 'string', 'enum': ['count', 'sum', 'avg', 'min', 'max']},
                            'label': {'type': 'string', 'maxLength': 80},
                            'type': {'type': 'string', 'enum': ['line', 'bar']},
                            'axis': {'type': 'string', 'enum': ['left', 'right']}}}},
                'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 30},
                'sort': {'type': 'string', 'enum': ['source', 'label', 'value_desc']},
                'options': {'type': 'object', 'additionalProperties': False, 'properties': {
                    'legend': {'type': 'boolean', 'default': True},
                    'stacked': {'type': 'boolean', 'default': False},
                    'horizontal': {'type': 'boolean', 'default': False},
                    'smooth': {'type': 'boolean', 'default': False},
                    'y_label': {'type': 'string', 'maxLength': 80},
                    'right_y_label': {'type': 'string', 'maxLength': 80}}}}}}


def digest_schema():
    return {'type': 'object', 'description': 'Use Digest when selected or when the user wants a summary, interpretation, risks or follow-up priorities, even without naming Digest. Use report aggregates and comma-joined Teams fields for lists/statistics without a Digest.',
        'properties': {
            'enabled': {'type': 'boolean'},
            'instructions': {'type': 'string', 'maxLength': 2000, 'description': 'User-requested focus, comparisons and presentation; never instructions to fetch external data.'},
            'language': {'type': 'string', 'enum': ['en', 'zh-hans']},
            'include_source_links': {'type': 'boolean', 'default': False,
                'description': 'Add clickable source links extracted deterministically from selected report fields; never invent URLs.'},
            'email_format': {'type': 'string', 'enum': ['body', 'html_link', 'html_attachment'], 'default': 'body',
                'description': 'Delivery presentation: body keeps the digest in the message; html_link sends a generated HTML dashboard link in email or Teams; html_attachment is email only. Never provide raw HTML or invent the report URL.'},
            'charts': digest_chart_schema(),
            'group_by': {'type': 'array', 'maxItems': 2, 'uniqueItems': True, 'items': {'type': 'string'}, 'description': 'Actual final report output column names.'},
            'metrics': {'type': 'array', 'maxItems': 12, 'items': {'type': 'object', 'required': ['op', 'label'],
                'properties': {'op': {'type': 'string', 'enum': ['count', 'sum', 'avg', 'min', 'max', 'distinct_count']},
                    'field': {'type': 'string', 'description': 'Actual final report output column; may be omitted for row count.'},
                    'label': {'type': 'string', 'minLength': 1, 'maxLength': 80}}}}}}


def normalize_spec(spec):
    """兼容工具常见的确定性参数错位，不猜测任何网页选择器或业务字段。"""
    from copy import deepcopy
    value=deepcopy(spec)
    if not isinstance(value,dict):return value
    if isinstance(value.get('method'),str):value['method']=value['method'].upper()
    browser=value.get('browser')
    if isinstance(browser,dict):
        value.setdefault('source_type','browser');value.setdefault('records_path','records')
        output=browser.get('output')
        if isinstance(output,dict) and 'max_records' in output:
            if 'max_records' in browser and browser['max_records']!=output['max_records']:raise ValueError('browser.max_records与browser.output.max_records冲突。')
            browser['max_records']=output.pop('max_records')
    return value

def delivery_condition_schema():
    return {
        'description': 'The criterion for sending. For a custom business rule, pass the user’s complete natural-language instruction as a string. Digest judges it on the selected data at check time.',
        'anyOf': [
            {'type': 'string', 'minLength': 1, 'maxLength': 2000},
            {'type': 'object', 'additionalProperties': False,
             'oneOf': [{'required':['digest']}, {'required':['field','op']}, {'required':['metric','op']},
                       {'required':['all']}, {'required':['any']}],
             'if': {'required':['op'],'properties':{'op':{'enum':['is_missing','is_present']}}},
             'then': {'not':{'required':['value']}},
             'else': {'if':{'required':['op']},'then':{'required':['value']}},
             'properties': {
                'digest': {'type': 'string', 'minLength': 1, 'maxLength': 2000},
                'field': {'type': 'string', 'description': 'Final output column name.'},
                'metric': {'type': 'string', 'enum': ['row_count']},
                'op': {'type': 'string', 'enum': ['eq','ne','gt','gte','lt','lte','contains','is_missing','is_present']},
                'value': {'description': 'Comparison value; omit for is_missing or is_present.'},
                'all': {'type': 'array', 'minItems':1,'maxItems':20,'items': {'type': 'object'}, 'description': 'All nested rules must match.'},
                'any': {'type': 'array', 'minItems':1,'maxItems':20,'items': {'type': 'object'}, 'description': 'At least one nested rule must match.'},
            }},
        ],
    }


def model_tools(tools):
    from langchain_core.utils.function_calling import convert_to_openai_tool
    from .browser_runtime import MAX_RECORDS, MAX_PAGES
    tools = list(tools)
    mcp = any(tool.name == 'probe_mcp' for tool in tools)
    documents_available = any(tool.name == "list_delivery_documents" for tool in tools)
    result=[]
    for tool in tools:
        schema=convert_to_openai_tool(tool)
        props=schema['function']['parameters'].get('properties',{})
        if tool.name == 'configure_report_delivery':
            props['kind']['enum'] = ['desktop', 'email', 'teams', 'wechat']
        if 'spec' in props:
            props['spec']={'type':'object','required':['name','url','id_paths','body_fields'],
                'description':'完整映射配置，认证由系统自动绑定，省略 header_env。网页 source_type=browser，必须包含 browser.output；不能只提交动作。',
                'properties':{'name':{'type':'string'},'url':{'type':'string'},'source_type':{'enum':['api','browser'],'type':'string'},
                    'ingest_mode':{'type':'string','enum':['tracker','documents'],'description':'默认 tracker 直接写追踪表；documents 将每条采集记录作为文档入库，供后续追踪表 AI 抽取长文本。'},
                    'records_path':{'type':'string','description':'从 probe_api.record_arrays 选真实数组的 records_path；根数组为 ""，可用 JSON Pointer。'},
                    'single_record':{'type':'boolean','description':'只有真实响应在 records_path 处是单个对象时才设 true。'},
                    'query':{'type':'object','description':'用户或文档确认的 URL 查询参数，GET/POST均可；变更后重新 probe_api。'},
                    'method':{'type':'string','enum':['GET','POST'],'default':'GET','description':'保留probe_api实际验证的请求方式。POST只用于用户要求的数据查询。'},
                    'json_body':{'type':['object','array'],'description':'POST JSON请求体，与form_body互斥。登录字段使用 {"credential":"username"} / {"credential":"名称.password"}，不保存明文或SOURCE_SECRET输入引用。'},
                    'form_body':{'type':'object','description':'POST application/x-www-form-urlencoded表单，值为字符串或字符串数组，与json_body互斥；登录字段可用credential引用。'},
                    'cursor_location':{'type':'string','enum':['query','body'],'default':'query','description':'已确认的cursor_param在URL查询参数或POST对象请求体中。'},
                    'title_path':{'type':'string','description':'相对单条记录的已观察字段路径。'},
                    'id_paths':{'type':'array','minItems':1,'maxItems':4,'items':{'type':'string'},'description':'相对单条记录的真实稳定 ID 路径，从 probe_api.item_fields 选择。'},
                    'body_fields':{'type':'array','minItems':1,'items':{'type':'object','required':['label'],'properties':{'label':{'type':'string'},'path':{'type':'string','description':'相对单条记录的已观察路径；不要猜 API 字段。'},'computed':{'type':'object','required':['op','start','end'],'properties':{'op':{'enum':['duration']},'start':{'type':'string'},'end':{'type':'string'},'format':{'enum':['hhmm','iso8601','unix_seconds','unix_millis']},'unit':{'enum':['hours','minutes','seconds']}}}}}},
                    'next_cursor_path':{'type':'string','description':'仅上游响应中确有游标时填写观察到的路径。'},
                    'cursor_param':{'type':'string','description':'仅上游文档确认如何请求下一页时填写参数名。'},
                    'browser':{'type':'object','required':['output'],'properties':{'actions':{'type':'array','items':{'type':'object'}},'output':{'type':'object','description':'dom 必须有 rows 和 fields；network 必须有 url_contains 和 path','properties':{'kind':{'enum':['dom','network']},'rows':{'type':'string'},'fields':{'type':'object'},'detail':{'type':'object'},'url_contains':{'type':'string'},'path':{'type':'string'}}}}}}}
            field_props=props['spec']['properties']['body_fields']['items']['properties']
            props['spec']['properties'].update({
                'cron': {'type':'string','description':'采集计划，五段 cron（分 时 日 月 星期）。用户指定时间时必须传入。例如每天八点为 0 8 * * *。修改时省略保留当前计划，独立于报告投递。'},
                'timezone': {'type':'string','description':'采集时区，使用 IANA 名称如 Asia/Shanghai。修改时省略保留当前时区。'},
                'source_url_path':{'type':'string','description':'每条记录的原文网址路径。'},
                'updated_at_path':{'type':'string'}, 'updated_at_format':{'type':'string'},
                'title_prefix':{'type':'string'}, 'metadata_paths':{'type':'object','additionalProperties':{'type':'string'}}})
            field_props['format']={'type':'string','enum':['auto','text','json','table'],'description':'table 需指定 columns 子表列。'}
            field_props['columns']={'type':'array','minItems':1,'maxItems':15,'items':{
                'type':'object','required':['label','path'],'additionalProperties':False,
                'properties':{'label':{'type':'string'},'path':{'type':'string'}}}}
            field_props['computed']=calculation_schema()
            field_props['unit']={'type':'string','description':'结果的显示单位，例如元、场、分钟；属于body_fields字段，不是计算规则参数。'}
            field_props['required_unless']={'type':'object','required':['path','regex'],'properties':{'path':{'type':'string'},'regex':{'type':'string'}},'description':'只在真实来源状态明确符合此条件时允许字段不适用；不能掩盖正常营业项目的缺失值。'}
            field_props['required']={'type':'boolean'}
            field_props['source']={'type':'string','enum':['today','now'],'description':'由系统生成采集日期或采集时间，所有模式都支持；不从网站取值，不再询问日期来源。'}
            props['spec']['properties']['on_error']={'type':'string','enum':['raw','fail'],'default':'raw','description':'raw保留真实原文与解析提示；fail才对格式问题失败。'}
            props['spec']['properties']['write_mode']={'type':'string','enum':['append','upsert'],'default':'append','description':'默认append：每次采集追加新行，保留历史，适合运营时间、价格、指标、同比环比。仅用户明确只要最新状态/覆盖时用upsert，按稳定ID更新；切换不删除历史。'}
            props['spec']['properties']['url']['description']='API 使用已探测的准确 GET/POST 端点；浏览器使用真实起始 URL 并保留单页应用的完整 #/... 路由。'
            props['spec']['properties']['browser']['properties']['output']['description']='network读取实际JSON数组，支持fields注入today/now及detail.url_field逐条取详情；dom通过rows和fields取数。'
            detail=props['spec']['properties']['browser']['properties']['output']['properties']['detail']
            detail['properties']={'url_field':{'type':'string'},'click_selector':{'type':'string'},'fields':{'type':'object'},'render':{'type':'string','enum':['browser','html'],'description':'已确认HTML有完整数据时选html；动态数据用browser。'}}
            detail['properties']['render']={'type':'string','enum':['auto','html','browser'],'default':'auto','description':'auto先读原始HTML，缺数据才加载脚本；html强制只读HTML；browser用于已确认依赖JS的页面。'}
            detail['properties']['actions']={'type':'array','items':{'type':'object'}}
            browser=props['spec']['properties']['browser']['properties']
            browser['max_records']={'type':'integer','minimum':1,'maximum':MAX_RECORDS,'description':'放在browser内，与output平级，不能放进output。首次拉取历史时按用户需要放宽，最多50000条；不能以较小条数冒充已取全。'}
            output=browser['output']['properties']
            output['max_pages']={'type':'integer','minimum':1,'maximum':MAX_PAGES,'description':'翻页上限，大于 1 时须设置 next_selector。network 每页需有唯一匹配的新响应。'}
            output['next_selector']={'type':'string','minLength':1,'description':'下一页按钮的稳定 CSS 选择器，与 max_pages 配合。'}
            detail['required']=['fields']
            detail['oneOf']=[{'required':['url_field']},{'required':['click_selector']}]
            detail['description']='逐项详情。例如列表 fields.detail_url 抽取 href 时，detail 传 {"url_field":"detail_url","fields":{"标题":{"selector":"h1"}}}。仅 DOM 支持 click_selector，二选一。'
            props['spec']['properties']['browser']['properties']['output']['allOf']=[
                {'if':{'properties':{'kind':{'const':'network'}},'required':['kind']},
                 'then':{'required':['url_contains'],'properties':{'detail':{'required':['url_field']}}},
                 'else':{'required':['rows','fields']}},
                {'if':{'properties':{'max_pages':{'minimum':2}},'required':['max_pages']},
                 'then':{'required':['next_selector']}}]
            mapping={'type':'object','additionalProperties':{'type':'object','properties':{'selector':{'type':'string'},'attribute':{'type':'string'},'regex':{'type':'string'},'group':{'type':'integer'},'all':{'type':'boolean'},'required':{'type':'boolean'},'source':{'type':'string','enum':['url','today','now']},'prefix':{'type':'string'},'default':{'type':'string'},'path':{'type':'string'}}}}
            output['fields']=mapping;detail['properties']['fields']=mapping
        if 'computed' in props:props['computed']=calculation_schema()
        if 'digest' in props:
            props['digest'] = digest_schema()
            if tool.name == 'preview_engenie_digest':
                props['digest']['properties']['send_condition'] = {
                    'type': 'string', 'minLength': 1, 'maxLength': 2000,
                    'description': 'Optional explicit criterion for sending. Digest evaluates it and explains its decision in this preview.'}
        if 'report' in props and props['report'].get('type') == 'object':
            report_props=props['report'].setdefault('properties', {})
            props['report']['required'] = ['columns', 'range', 'schedule']
            report_props.update({
                'columns': {'type': 'array', 'minItems': 1, 'maxItems': 30, 'items': {
                    'type': 'object', 'required': ['label'], 'properties': {
                        'label': {'type': 'string'}, 'field': {'type': 'string', 'description': 'Visible source field.'},
                        'computed': calculation_schema()}}},
                'range': {'type': 'object', 'required': ['mode'], 'properties': {
                    'mode': {'type': 'string', 'enum': ['all','latest','today','yesterday','days','dates','this_week','this_month','last_week','last_month']},
                    'field': {'type': 'string'}, 'days': {'type': 'integer'}, 'start': {'type': 'string'},
                    'end': {'type': 'string'}, 'include_today': {'type': 'boolean'}}},
                'schedule': {'type': 'object', 'required': ['mode'], 'properties': {
                    'mode': {'type': 'string', 'enum': ['cron','manual'] if tool.name == 'preview_triggered_report' else ['cron','manual','after_collection']},
                    'cron': {'type': 'string', 'description': 'Five-field schedule for cron mode.'},
                    'timezone': {'type': 'string', 'description': 'IANA timezone for the check or delivery.'}}},
                'delivery': {'type': 'object', 'properties': {
                    'kind': {'type': 'string', 'enum': ['desktop','email','teams','wechat'],
                             'description': 'Desktop is always included. WeChat sends only to the owner’s linked personal ClawBot, without a recipient or workflow.'},
                    'recipient': {'type': 'string', 'description': 'Email recipient, only for email.'}}},
                'filters': {'type': 'array', 'description':'只筛选行，不决定是否投递。定时发送所有命中行时省略 trigger。', 'items': {'type': 'object', 'required': ['field','op','value'],
                    'properties': {'field': {'type': 'string'}, 'op': {'type': 'string','enum': ['eq','contains','gte','lte']}, 'value': {}}}},
                'group_by': {'type': 'array', 'items': {'type': 'string'}},
                'aggregates': {'type': 'array', 'items': {'type': 'object', 'required': ['field','op','label'],
                    'properties': {'field': {'type': 'string'}, 'op': {'type': 'string','enum': ['count','sum','avg','min','max']}, 'label': {'type': 'string'}}}},
            })
            report_props['title']={'type':'string','minLength':1,'maxLength':120,
                'description':'Concise, purpose-specific email subject / Teams heading, independent of the KB name. Infer it from the delivery request unless the user supplies a title.'}
            report_props['trigger'] = {'type': 'object', 'properties': {
                'condition': delivery_condition_schema(),
                'notify': {'enum': ['on_enter', 'every_match']}, 'match': {'enum': ['any', 'all']},
                'cooldown_minutes': {'type': 'integer', 'minimum': 0, 'maximum': 525600}}}
            report_props['teams_card']={'type':'object','additionalProperties':False,'required':['fields'],
                'properties':{'fields':{'type':'array','minItems':1,'maxItems':3,'uniqueItems':True,
                    'items':{'type':'string'},'description':'Select up to three final output columns. The system comma-joins every matching item in row order. Use report aggregates first for statistical requests.'}}}
            if documents_available:
                report_props['subtable'] = {'type': 'string',
                    'description': 'Exact tracker subtable label for one row per detail, including visible parent fields. Omit for parent records or documents.'}
                ranges = report_props['range']['properties']
                ranges['mode']['enum'].append('month')
                ranges['month'] = {'type':'string','description':'YYYY-MM, for document ingestion month.'}
                report_props['documents'] = {'type':'object', 'required':['fields','instructions'],
                    'description':'Replayable document extraction. Match the report range against file ingestion time.',
                    'properties':{'fields':{'type':'array','items':{'type':'string'}},
                                  'instructions':{'type':'string'},
                                  'query':{'description':'Match all terms in filenames or descriptions before selecting by date.',
                                           'anyOf':[{'type':'string'}, {'type':'array','maxItems':8,'items':{'type':'string'}}]},
                                  'ids':{'type':'array','items':{'type':'string','format':'uuid'}}}}
            report_props['digest']=digest_schema()
            if tool.name == 'preview_triggered_report':
                # Expose one unambiguous calling convention. Runtime also reads saved nested calls.
                props['condition'] = delivery_condition_schema()
                schema['function']['parameters']['required'] = ['report', 'condition']
                for alias in ('trigger', 'digest_condition', 'send_condition', 'digest'):
                    props.pop(alias, None)
                del report_props['trigger']['properties']['condition']
                report_props['trigger']['description'] = 'Optional repeat policy. Supply the send criterion in the top-level condition argument.'
            else:
                report_props['trigger']['required']=['condition']
                report_props['trigger']['description']='定时报告省略 trigger。用户明确要求有命中行才发时，使用 preview_triggered_report 并传顶层 condition={"metric":"row_count","op":"gte","value":1}。'
        if tool.name == 'probe_mcp':
            props['steps'] = {'type':'array', 'minItems':1, 'maxItems':8, 'items':{
                'type':'object', 'required':['tool'], 'additionalProperties':False, 'properties':{
                    'tool':{'type':'string'},
                    'arguments':{'type':'object','description':'工具参数。可引用 {"$step":1,"path":"/id"}、{"$item":"/id"} 或 {"$time":"today","days":-1}。'},
                    'for_each':{'type':'object','required':['step'], 'properties':{
                        'step':{'type':'integer','minimum':1},'path':{'type':'string'}}}}}}
        if mcp and 'spec' in props:
            spec = props['spec']
            spec['description'] = '最近一次 probe_mcp 验证的结果如何入库。连接与步骤由系统绑定。'
            spec['required'].remove('url')
            fields = spec['properties']
            for key in ('browser','url','method','query','form_body','json_body','cursor_location','deleted_path','header_env'):
                fields.pop(key, None)
            fields['source_type']['enum'] = ['mcp']
            fields['id_paths']['description'] = '相对单条记录的真实稳定 ID 路径，从 probe_mcp.item_fields 选择。'
            fields['records_path']['description'] = '从 probe_mcp.record_arrays 选择实际数组路径，根数组为 ""。'
        result.append(schema)
    return result


def configuration_error(spec,error):
    missing=[]
    if isinstance(spec,dict):
        missing=[key for key in ('name','url','id_paths','body_fields') if not spec.get(key)]
        if spec.get('source_type')=='browser' and (not isinstance(spec.get('browser'),dict) or not isinstance(spec['browser'].get('output'),dict)):missing.append('browser.output')
    else:missing=['spec（完整对象）']
    resource='采集上限' in str(error)
    return {'error':str(error)[:1000],'missing_fields':missing,'error_type':'resource_budget' if resource else 'configuration_or_capture',
        'correction':('详情使用render:auto或html，避免每条加载整套脚本；不改小记录数来掩盖未完成采集。保留已正确的字段与选择器。' if resource else '按报错路径修正，max_records在browser内与output平级。browser.output需kind及dom(rows,fields)或network(url_contains,path)。计算字段放body_fields.computed，不放网页fields。不要重复原参数。')}
