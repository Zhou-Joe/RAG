"""Start a disposable EnGenie server for the packaged desktop smoke test."""
import json
import os
from pathlib import Path
import secrets
import socket
import sys
from unittest.mock import patch

root = Path(sys.argv[1])
data = root / 'data'
data.mkdir()
os.environ.update(FOS_DATA_DIR=str(data), APP_BASE_PATH='', DJANGO_SETTINGS_MODULE='fos_rag.settings', AIGAME_MYID='0')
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
KnowledgeBase.objects.create(name='不可见库', slug='hidden', created_by=other, visibility='individual')
for n in (1, 2):
    (root / f'抽检材料{n}.csv').write_text(f'part,count\nA{n},{n}\n', encoding='utf-8')
evidence = ['CASE-101', 'REVIEW-202', 'APPROVED-303']
for name, marker in zip(['application.txt', 'review.txt', 'approval.txt'], evidence):
    (root / name).write_text(marker, encoding='utf-8')


def extract(prompt):
    assert all(marker in prompt for marker in evidence)
    return json.dumps({'Evidence': ' / '.join(evidence)})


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
