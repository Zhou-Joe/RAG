from threading import Event
from django.core.management.base import BaseCommand,CommandError
from kb.sharepoint_sync import run_due as run_folders_due, watch_folders
from kb.feed_reports import run_due,watch_reports


class Command(BaseCommand):
    help='执行报告发送计划和 SharePoint 文件夹同步；也可由 run_feed_scheduler 一同运行。'

    def add_arguments(self,parser):
        parser.add_argument('--interval',type=int,default=30)
        parser.add_argument('--once',action='store_true')

    def handle(self,*args,**options):
        if not 5<=options['interval']<=60:raise CommandError('扫描间隔必须为5至60秒。')
        if options['once']:
            for delivery in run_due():self.stdout.write(str(delivery.pk)+' '+delivery.status)
            run_folders_due()
            return
        stop=Event()
        self.stdout.write('Independent report scheduler started.')
        folders = watch_folders(stop, options['interval'])
        try:watch_reports(stop,options['interval'],self.stderr.write)
        except KeyboardInterrupt:stop.set();self.stdout.write('Report scheduler stopped.')
        finally:
            stop.set()
            folders.join(timeout=2)
