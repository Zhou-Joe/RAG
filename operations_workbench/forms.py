"""Administrator forms for the workbench's two read-only connections."""

import os

from django import forms
from django.core.validators import RegexValidator
from django.views.decorators.debug import sensitive_variables

from . import runtime, sources_splunk


class ConnectionForm(forms.Form):
    password_key = ""
    defaults = {}
    groups = ()

    def field_groups(self):
        for label, names, collapsible in self.groups:
            fields = [self[name] for name in names]
            yield {
                "label": label, "fields": fields, "collapsible": collapsible,
                "has_errors": self.is_bound and any(field.errors for field in fields),
            }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            value = runtime.option(name, self.defaults.get(name, ""))
            field.disabled = "OPERATIONS_" + name in os.environ
            if name != self.password_key:
                self.initial[name] = value
            if field.disabled:
                field.help_text = "由部署环境管理。"
            elif name == self.password_key and value:
                field.help_text = "已保存密码，留空保留当前密码。"

    @sensitive_variables()
    def clean(self):
        values = super().clean()
        for name, value in tuple(values.items()):
            if isinstance(value, str) and any(char in value for char in ("\r", "\n", "\x00")):
                self.add_error(name, "请输入单行内容。")
        return values

    @sensitive_variables()
    def updates(self):
        return {
            name: str(value) if value is not None else ""
            for name, value in self.cleaned_data.items()
            if not self.fields[name].disabled and (name != self.password_key or value)
        }


class OracleConnectionForm(ConnectionForm):
    password_key = "DOWNTIME_DB_PASSWORD"
    defaults = {"DOWNTIME_DB_PORT": "1541", "DOWNTIME_DB_DRIVER": "auto"}
    groups = (
        ("服务器", ("DOWNTIME_DB_HOST", "DOWNTIME_DB_PORT", "DOWNTIME_DB_SERVICE", "DOWNTIME_DB_DRIVER"), False),
        ("登录凭据", ("DOWNTIME_DB_USER", "DOWNTIME_DB_PASSWORD"), False),
        ("TNS 路由", ("DOWNTIME_TNS_NAME", "DOWNTIME_DB_TNS_ALIAS", "DOWNTIME_DB_TNS"), True),
    )

    DOWNTIME_DB_HOST = forms.RegexField(
        r"\A[a-zA-Z0-9.:-]+\Z", label="Oracle 主机", max_length=253, required=False,
    )
    DOWNTIME_DB_PORT = forms.IntegerField(label="Oracle 端口", min_value=1, max_value=65535)
    DOWNTIME_DB_SERVICE = forms.CharField(label="Oracle 服务名", max_length=255, required=False)
    DOWNTIME_DB_USER = forms.CharField(label="Oracle 只读账号", max_length=255)
    DOWNTIME_DB_PASSWORD = forms.CharField(
        label="Oracle 密码", required=False, strip=False, max_length=1024,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    DOWNTIME_DB_DRIVER = forms.ChoiceField(
        label="Oracle 驱动", choices=(("auto", "Python (Thin)"), ("jdbc", "JDBC")),
    )
    DOWNTIME_DB_TNS_ALIAS = forms.CharField(label="TNS 显示名称", max_length=255, required=False)
    DOWNTIME_TNS_NAME = forms.CharField(
        label="TNS 连接别名", max_length=255, required=False,
        help_text="JDBC 优先使用此别名，其次使用 TNS 描述符，再使用主机与服务名。",
    )
    DOWNTIME_DB_TNS = forms.CharField(label="TNS 连接描述符", max_length=2048, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        mode = str(self.initial["DOWNTIME_DB_DRIVER"]).strip().lower()
        self.initial["DOWNTIME_DB_DRIVER"] = "jdbc" if mode == "jdbc" else "auto"

    def clean(self):
        values = super().clean()
        uses_alias = values.get("DOWNTIME_DB_DRIVER") == "jdbc" and (
            values.get("DOWNTIME_TNS_NAME") or values.get("DOWNTIME_DB_TNS")
        )
        if not uses_alias:
            for name in ("DOWNTIME_DB_HOST", "DOWNTIME_DB_SERVICE"):
                if name in values and not values[name]:
                    self.add_error(name, "请填写此项，或为 JDBC 指定 TNS 连接。")
        return values


class SplunkConnectionForm(ConnectionForm):
    password_key = "SPLUNK_PASSWORD"
    defaults = {"SPLUNK_PORT": "8089"}
    groups = (
        ("服务器", ("SPLUNK_HOST", "SPLUNK_PORT"), False),
        ("登录凭据", ("SPLUNK_USER", "SPLUNK_PASSWORD"), False),
        ("TLS 证书", ("SPLUNK_CERT_SHA256", "SPLUNK_CA_BUNDLE"), True),
    )

    SPLUNK_HOST = forms.CharField(
        label="Splunk 主机", max_length=253,
        validators=[RegexValidator(r"\A[a-zA-Z0-9.-]+\Z", "请输入主机名，省略协议、端口和路径。")],
    )
    SPLUNK_PORT = forms.IntegerField(label="Splunk API 端口", min_value=1, max_value=65535)
    SPLUNK_USER = forms.CharField(label="Splunk 只读账号", max_length=255)
    SPLUNK_PASSWORD = forms.CharField(
        label="Splunk 密码", required=False, strip=False, max_length=1024,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    SPLUNK_CERT_SHA256 = forms.CharField(label="证书 SHA-256 指纹", required=False, max_length=128)
    SPLUNK_CA_BUNDLE = forms.CharField(
        label="CA 证书文件路径", required=False, max_length=1024,
        help_text="填写后优先使用此 CA 验证 Splunk 服务器证书。",
    )

    def clean_SPLUNK_CERT_SHA256(self):
        value = self.cleaned_data["SPLUNK_CERT_SHA256"]
        if not value:
            return ""
        try:
            return sources_splunk._fingerprint(value).hex()
        except sources_splunk.SplunkUnavailable as exc:
            raise forms.ValidationError("请输入有效的 SHA-256 证书指纹。") from exc
