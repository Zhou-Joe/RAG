"""Build a tenant-neutral Power Automate package with one embedded M365 connection."""
import base64
import io
import json
import uuid
import zipfile
from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone

from .sharepoint_client import FolderError, folder_path

APIS = "/providers/Microsoft.PowerApps/apis/"
FLOWS = "/providers/Microsoft.Flow/flows/"
PAGE_LIMIT = 5000


def _caller(value):
    value = value.strip()
    try:
        return str(uuid.UUID(value))
    except ValueError:
        try:
            validate_email(value)
        except ValidationError:
            raise FolderError("请填写允许调用的工作账号邮箱或服务主体对象 ID。") from None
    return value


def _literal(value):
    if "@{" in value or value.startswith("@"):
        encoded = base64.b64encode(value.encode()).decode("ascii")
        return f"@base64ToString('{encoded}')"
    return value


def _response(code, body, content_type="application/json", after=None):
    return {"type": "Response", "kind": "Http", "runAfter": after or {}, "inputs": {
        "statusCode": code, "headers": {"Content-Type": content_type}, "body": body}}


def build_package(post):
    provider = post.get("provider", "sharepoint")
    if provider not in ("sharepoint", "onedrive"):
        raise FolderError("请选择文件来源。")
    caller = _caller(post.get("caller", ""))
    sp = provider == "sharepoint"
    connector = "shared_sharepointonline" if sp else "shared_onedriveforbusiness"
    label = "SharePoint" if sp else "OneDrive for Business"
    if sp:
        site = post.get("site", "").strip().rstrip("/")
        try:
            parts = urlsplit(site)
            valid = (parts.scheme == "https" and (parts.hostname or "").endswith((".sharepoint.com", ".sharepoint.cn"))
                     and not parts.query and not parts.fragment and not parts.username and not parts.password
                     and parts.port in (None, 443) and not any(ord(c) < 32 or c in "@\\{}" for c in site))
        except ValueError:
            valid = False
        if not valid:
            raise FolderError("请填写 SharePoint 站点的 HTTPS 地址。")
        folder = folder_path(post.get("folder", ""))
        if not folder:
            raise FolderError("请选择要监控的文件夹。")
        library = post.get("library", "").strip()
        if not library or len(library) > 255:
            raise FolderError("请填写文档库的名称或 ID。")
        listing = {"dataset": site, "table": _literal(library), "folderPath": _literal("/" + folder)}
        content = {"dataset": site, "id": "@first(body('MatchFile'))?['{Identifier}']", "inferContentType": True}
        identifier = "{Identifier}"
    else:
        folder_id = post.get("drive_folder", "").strip() or "__SELECT_FOLDER_IN_DESIGNER__"
        if len(folder_id) > 4000 or any(ord(c) < 32 for c in folder_id):
            raise FolderError("文件夹标识无效。")
        listing = {"id": _literal(folder_id)}
        content = {"id": "@first(body('MatchFile'))?['Id']", "inferContentType": True}
        identifier = "Id"

    def action(operation, parameters):
        return {"type": "OpenApiConnection", "runAfter": {}, "inputs": {
            "host": {"apiId": APIS + connector, "connectionName": connector, "operationId": operation},
            "parameters": parameters, "authentication": "@parameters('$authentication')"}}

    list_action = action("GetFileItems" if sp else "ListFolderV2", listing)
    folder_flag = "{IsFolder}" if sp else "IsFolder"
    match = {"type": "Query", "runAfter": {}, "inputs": {
        "from": "@body('ListFolder')['value']",
        "where": f"@and(equals(item()?['{identifier}'], triggerBody()?['id']), not(equals(item()?['{folder_flag}'], true)))"}}
    read = action("GetFileContent", content)
    allowed = {"type": "If", "runAfter": {"MatchFile": ["Succeeded"]},
               "expression": {"equals": ["@length(body('MatchFile'))", 1]},
               "actions": {"ReadFile": read,
                           "ReturnFile": _response(200, "@body('ReadFile')", "application/octet-stream", {"ReadFile": ["Succeeded"]}),
                           "ReadFailed": _response(502, {"error": "file_read_failed"}, after={"ReadFile": ["Failed", "TimedOut"]})},
               "else": {"actions": {"NotInFolder": _response(404, {"error": "file_not_in_folder"})}}}
    dispatch = {"type": "If", "runAfter": {}, "expression": {"equals": ["@triggerBody()?['operation']", "content"]},
                "actions": {"MatchFile": match, "CheckFile": allowed},
                "else": {"actions": {"ReturnList": _response(200, "@body('ListFolder')")}}}
    actions = {"ListFolder": list_action,
               "ListFailed": _response(502, {"error": "folder_list_failed"}, after={"ListFolder": ["Failed", "TimedOut"]})}
    schema = {"operation": {"type": "string"}, "id": {"type": "string"}}
    if sp:
        # Keyset pagination on SharePoint's indexed list ID also makes each content
        # request a single folder-scoped lookup, independent of the number of files.
        listing.update({"$orderby": "ID asc", "$top": 200, "$filter":
            "@if(equals(triggerBody()?['operation'], 'content'), "
            "concat('ID eq ', string(int(coalesce(triggerBody()?['itemId'], 0)))), "
            "concat('ID gt ', string(int(coalesce(triggerBody()?['cursor'], '0')))))"})
        schema.update({"cursor": {"type": "string"}, "itemId": {"type": "integer"}})
        dispatch["runAfter"] = {"ListFolder": ["Succeeded"]}
        dispatch["else"] = {"actions": {"ReturnList": _response(200, {
            "value": "@body('ListFolder')['value']",
            "nextCursor": "@if(empty(body('ListFolder')['value']), '', string(last(body('ListFolder')['value'])?['ID']))"})}}
        actions["Dispatch"] = dispatch
    else:
        list_action["runtimeConfiguration"] = {"paginationPolicy": {"minimumItemCount": PAGE_LIMIT}}
        actions["CheckListing"] = {"type": "If", "runAfter": {"ListFolder": ["Succeeded"]}, "expression": {"or": [
            {"greaterOrEquals": ["@length(body('ListFolder')['value'])", PAGE_LIMIT]},
            {"not": {"equals": ["@empty(body('ListFolder')?['nextLink'])", True]}},
            {"not": {"equals": ["@empty(body('ListFolder')?['@odata.nextLink'])", True]}}]},
            "actions": {"TooManyFiles": _response(409, {"error": "folder_listing_incomplete"})},
            "else": {"actions": {"Dispatch": dispatch}}}
    definition = {
        "$schema": "https://schema.management.azure.com/providers/Microsoft.Logic/schemas/2016-06-01/workflowdefinition.json#",
        "contentVersion": "1.0.0.0",
        "parameters": {"$connections": {"type": "Object", "defaultValue": {}},
                       "$authentication": {"type": "SecureObject", "defaultValue": {}}},
        "triggers": {"manual": {"type": "Request", "kind": "Http", "inputs": {
            "triggerAuthenticationType": "User", "triggerAllowedUsers": caller,
            "schema": {"type": "object", "properties": schema}}}},
        "actions": actions,
        "outputs": {}}
    flow, api, connection = [str(uuid.uuid4()) for _ in range(3)]
    title = "EnGenie · " + label + " folder"
    asset = {"name": flow, "id": FLOWS + flow, "type": "Microsoft.Flow/flows", "properties": {
        "apiId": APIS + "shared_logicflows", "displayName": title, "definition": definition,
        "connectionReferences": {connector: {"id": APIS + connector, "connectionName": connection,
                                             "source": "Embedded", "tier": "NotSpecified"}},
        "flowFailureAlertSubscribed": False}}
    resources = {
        flow: {"type": "Microsoft.Flow/flows", "suggestedCreationType": "New", "creationType": "Existing, New, Update",
               "details": {"displayName": title}, "configurableBy": "User", "hierarchy": "Root", "dependsOn": [api, connection]},
        api: {"id": APIS + connector, "name": connector, "type": "Microsoft.PowerApps/apis", "suggestedCreationType": "Existing",
              "details": {"displayName": label}, "configurableBy": "System", "hierarchy": "Child", "dependsOn": []},
        connection: {"type": "Microsoft.PowerApps/apis/connections", "suggestedCreationType": "Existing", "creationType": "Existing",
                     "details": {"displayName": label}, "configurableBy": "User", "hierarchy": "Child", "dependsOn": [api]}}
    base = "Microsoft.Flow/flows/"
    files = {"manifest.json": {"schema": "1.0", "details": {"displayName": title, "description": "",
                "createdTime": timezone.now().isoformat(), "packageTelemetryId": str(uuid.uuid4()), "creator": "EnGenie",
                "sourceEnvironment": ""}, "resources": resources},
             base + "manifest.json": {"packageSchemaVersion": "1.0", "flowAssets": {"assetPaths": [flow]}},
             base + flow + "/definition.json": asset, base + flow + "/apisMap.json": {connector: api},
             base + flow + "/connectionsMap.json": {connector: connection}}
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as package:
        for name, value in files.items():
            package.writestr(name, json.dumps(value, ensure_ascii=False))
    return stream.getvalue()
