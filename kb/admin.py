"""Django admin 注册。"""
from __future__ import annotations

from django.contrib import admin
from django.db.models import Q
from django.forms import ModelForm
from django.http import HttpRequest
from django.urls import reverse
from django.utils.html import format_html
from django.utils.safestring import SafeString

from . import access
from .models import Document, KnowledgeBase, StructuredDataset, StructuredRecord


@admin.register(KnowledgeBase)
class KnowledgeBaseAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "is_folder", "department", "parent", "doc_count", "chunk_count", "created_at")
    list_filter = ("is_folder", "department")
    search_fields = ("name", "slug", "department")
    prepopulated_fields = {"slug": ("name",)}
    list_editable = ("is_folder", "department")
    readonly_fields = ("created_by",)
    exclude = ("contributors",)

    def get_readonly_fields(self, request: HttpRequest, obj: KnowledgeBase | None = None) -> tuple[str, ...]:
        fields = super().get_readonly_fields(request, obj)
        if obj and access.can_manage_contributors(request.user, obj):
            if access.file_upload_libraries().filter(pk=obj.pk).exists() or obj.contributors.exists():
                return (*fields, "contributor_settings_link")
        return fields

    @admin.display(description="贡献者")
    def contributor_settings_link(self, obj: KnowledgeBase) -> SafeString:
        return format_html('<a href="{}">管理贡献者</a>', reverse("kb:team_settings", args=[obj.slug]))

    def get_form(self, request: HttpRequest, obj: KnowledgeBase | None = None, **kwargs) -> type[ModelForm]:
        form = super().get_form(request, obj, **kwargs)
        if obj and obj.visibility == "shared" and obj.created_by_id != request.user.pk:
            # 改为个人库会清空贡献者；移入个人文件夹也会继承其访问范围。
            if "visibility" in form.base_fields:
                form.base_fields["visibility"].disabled = True
            if "parent" in form.base_fields:
                parent = form.base_fields["parent"]
                parent.queryset = parent.queryset.filter(visibility="shared")
        return form

    def get_queryset(self,request):return super().get_queryset(request).filter(access.managed_q(request.user))
    def save_model(self,request,obj,form,change):
        if not change:obj.created_by=request.user
        super().save_model(request,obj,form,change)
    def formfield_for_foreignkey(self,db_field,request,**kwargs):
        if db_field.name=='parent':kwargs['queryset']=access.managed_kbs(request.user).filter(is_folder=True)
        return super().formfield_for_foreignkey(db_field,request,**kwargs)


@admin.register(Document)
class DocumentAdmin(admin.ModelAdmin):
    def get_queryset(self,request):return super().get_queryset(request).filter(access.managed_q(request.user,'kb__'))
    def formfield_for_foreignkey(self,db_field,request,**kwargs):
        if db_field.name=='kb':kwargs['queryset']=access.managed_kbs(request.user)
        return super().formfield_for_foreignkey(db_field,request,**kwargs)
    list_display = ("original_name", "kb", "status", "chunk_count", "created_at")
    list_filter = ("status",)
    search_fields = ("original_name",)


@admin.register(StructuredDataset)
class StructuredDatasetAdmin(admin.ModelAdmin):
    def get_queryset(self,request):return super().get_queryset(request).filter(Q(kb__isnull=True)|access.managed_q(request.user,'kb__'))
    def formfield_for_foreignkey(self,db_field,request,**kwargs):
        if db_field.name=='kb':kwargs['queryset']=access.managed_kbs(request.user)
        return super().formfield_for_foreignkey(db_field,request,**kwargs)
    list_display = ("source_name", "kind", "row_count", "active", "imported_by", "created_at")
    list_filter = ("kind", "active")
    search_fields = ("name", "source_name")


@admin.register(StructuredRecord)
class StructuredRecordAdmin(admin.ModelAdmin):
    def get_queryset(self,request):return super().get_queryset(request).filter(Q(dataset__kb__isnull=True)|access.managed_q(request.user,'dataset__kb__'))
    def formfield_for_foreignkey(self,db_field,request,**kwargs):
        if db_field.name=='dataset':kwargs['queryset']=StructuredDataset.objects.filter(Q(kb__isnull=True)|access.managed_q(request.user,'kb__'))
        return super().formfield_for_foreignkey(db_field,request,**kwargs)
    list_display = ("drawing_no", "part_no", "part_name", "g_code", "scp_level", "dataset", "row_number")
    list_filter = ("dataset__kind",)
    search_fields = ("drawing_no", "part_no", "part_name", "g_code", "equipment", "apex_no")
