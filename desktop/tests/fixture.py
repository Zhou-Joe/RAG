"""Start a disposable EnGenie server for the packaged desktop smoke test."""
import hashlib
import json
import os
import re
from pathlib import Path
import secrets
import socket
import sys
from zipfile import ZipFile
from unittest.mock import patch

root = Path(sys.argv[1])
data = root / 'data'
data.mkdir()
release_dir = data / 'desktop-releases'
os.environ.update(FOS_DATA_DIR=str(data), ENGENIE_DESKTOP_RELEASE_DIR=str(release_dir), APP_BASE_PATH='', DJANGO_SETTINGS_MODULE='fos_rag.settings', AIGAME_MYID='0')
sys.path.insert(0, os.getcwd())
import django
django.setup()

from django.contrib.auth import get_user_model
from django.core.management import call_command
from langchain_core.messages import AIMessage
from kb.models import KbTracker, KnowledgeBase, SiteConfig
from kb.tests.test_conversation_context import ConversationModel, call
from kb.tests.test_ovisocr_ingestion import LocalTestEmbeddings

call_command('migrate', verbosity=0)
version = '9.9.9'
(release_dir/version).mkdir(parents=True)
for target in ('darwin-arm64','darwin-x64','win32-x64','win32-arm64'):
    release = release_dir / version / ('EnGenie-'+target+'.zip')
    with ZipFile(release,'w') as archive:
        archive.writestr('fixture.txt','Desktop update '+target)
    body = release.read_bytes()
    metadata = {'version':version,'target':target,'size':len(body),'sha256':hashlib.sha256(body).hexdigest()}
    if target.startswith('win32'):
        installer = b'MZ fixture installer'
        release.with_suffix('.exe').write_bytes(installer)
        metadata['installer'] = {'size':len(installer),'sha256':hashlib.sha256(installer).hexdigest()}
    release.with_suffix('.json').write_text(json.dumps(metadata))
password = secrets.token_urlsafe(24)
user = get_user_model().objects.create_user('desk-test', password=password)
kb = KnowledgeBase.objects.create(name='桌面验收 · 表格', slug='desk-sheets', is_folder=True, created_by=user,
                                  visibility='individual', table_query=True, purpose=KnowledgeBase.Purpose.SHEETS)
KbTracker.objects.create(kb=kb, enabled=True, fields=[])
for slug, title, purpose in [('manuals', '产品手册', 'documents'), ('records', '质量记录', 'records'), ('gallery', '现场照片', 'gallery')]:
    library = KnowledgeBase.objects.create(name=title, slug=slug, created_by=user, visibility='individual', purpose=purpose)
    if slug == 'records':
        KbTracker.objects.create(kb=library, enabled=True, fields=[{'label': 'Evidence'}])
other = get_user_model().objects.create_user('desk-peer')
for i, name in enumerate(['设备运行日报','园区月度统计','能耗与水量','项目成本明细']):
    KnowledgeBase.objects.create(name=name,slug=f'sheet-{i}',purpose='spreadsheets',created_by=user,visibility='individual')
for i in range(12):
    KnowledgeBase.objects.create(name=f'维护手册 {i+1:02d}',slug=f'manual-{i}',purpose='documents',created_by=user,visibility='individual')
KnowledgeBase.objects.create(name='项目资料',slug='cloud-files',purpose='sharepoint',created_by=user,visibility='individual')
from kb import feed_reports
from kb.models import FeedReportPlan
record_tracker = KbTracker.objects.get(kb__slug="records")
sample = record_tracker.rows.create(status="done", values={"Evidence":"Companion fixture"})
report = FeedReportPlan.objects.create(tracker=record_tracker, created_by=user)
delivery = feed_reports.send(report, spec={"kind":"report", "title":"Companion delivery check",
    "range":{"mode":"all"},"columns":[{"field":"Evidence","label":"Evidence"}],"schedule":{"mode":"manual"}})
assert delivery.status == "accepted", delivery.error
sample.delete()
KnowledgeBase.objects.create(name='不可见库', slug='hidden', created_by=other, visibility='individual')
for n in (1, 2):
    (root / f'抽检材料{n}.csv').write_text(f'part,count\nA{n},{n}\n', encoding='utf-8')
evidence = ['CASE-101', 'REVIEW-202', 'APPROVED-303']
for name, marker in zip(['application.txt', 'review.txt', 'approval.txt'], evidence):
    (root / name).write_text(marker, encoding='utf-8')


def extract(prompt):
    assert all(marker in prompt for marker in evidence)
    sources = []
    for name, marker in zip(['application.txt', 'review.txt', 'approval.txt'], evidence):
        reference = re.search(r'【(D\d+\.\d+) \| '+re.escape(name)+r'(?: · [^】]*)?】', prompt)
        assert reference, name
        sources.append({'id':reference[1], 'quote':marker})
    return json.dumps({'cells':[{'field':'Evidence','value':' / '.join(evidence),'sources':sources}]})


config = SiteConfig.get()
config.embedding_dimensions, config.embedding_model = 4, 'fixture-embedding'
config.embedding_base_url = 'http://127.0.0.1:9999/v1'
config.qa_enhance = False
config.save()
with socket.socket() as sock:
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
teaching = 'Our team files completed handovers in the cedar binder.'
chat_model = ConversationModel(responses=[call('save_personal_memory', {'quote': teaching}, 'desktop-teach'),
                                           AIMessage(content='Understood.'),
                                           call('search_personal_memory', {'query': 'completed handovers binder'}, 'desktop-recall'),
                                           AIMessage(content='Use the cedar binder for finished shift records.')])
print(json.dumps({'base': f'http://127.0.0.1:{port}/', 'user': user.username, 'pw': password, 'teaching': teaching}), flush=True)
with (patch('kb.pipeline._embeddings', return_value=LocalTestEmbeddings()),
      patch('kb.agent._get_llm', return_value=chat_model),
      patch('kb.tracker._llm_invoke', side_effect=extract)):
    call_command('runserver', f'127.0.0.1:{port}', use_reloader=False)
