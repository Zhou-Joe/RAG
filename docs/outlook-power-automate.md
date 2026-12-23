# Connect a work Outlook folder to EnGenie

Use one Power Automate cloud flow per mailbox folder. EnGenie calls the flow using the Entra application saved in **Profile → Microsoft Entra connection**. The Office 365 Outlook connector uses a separate work account with access to that folder. This setup requires no direct Microsoft Graph permission for EnGenie, desktop agent, or inbound network access to EnGenie.

## Create the flow

1. In [Power Automate](https://make.powerautomate.com/), create a cloud flow with **When an HTTP request is received**. Use POST. Set **Who can trigger the flow?** to **Specific users in my tenant**. In **Allowed users**, enter only the service principal’s **Object ID** from **Microsoft Entra admin center → Enterprise applications → All applications → your application → Overview**. The application’s client ID and app registration object ID are different identifiers. [Leaving Allowed users blank allows the whole tenant](https://learn.microsoft.com/en-us/power-automate/oauth-authentication). If this option is unavailable, check with your administrator.
2. **Request Body JSON Schema** can stay empty when using the expressions below. To validate the request, paste this schema.

```json
{
  "type": "object",
  "properties": {
    "searchQuery": {"type": "string"},
    "top": {"type": "integer", "minimum": 1, "maximum": 1000},
    "includeAttachments": {"type": "boolean"}
  },
  "required": ["searchQuery", "top", "includeAttachments"]
}
```

3. Add [Office 365 Outlook → Get emails (V3)](https://learn.microsoft.com/en-us/connectors/office365/#get-emails-(v3)), sign in and rename the action `GetEmails`. Show advanced parameters. Enter the three expressions through **fx**.

| Field | Setting |
| --- | --- |
| Folder | Select a dedicated folder with the mail intended for this KB |
| Original Mailbox Address | Leave blank for your work mailbox, or enter the shared mailbox address |
| Fetch Only Unread Messages | No |
| Only with Attachments | No |
| From, Subject Filter | Leave blank. These filters check only the first 250 messages |
| Search Query | `triggerBody()?['searchQuery']` |
| Top | `triggerBody()?['top']` |
| Include Attachments | `triggerBody()?['includeAttachments']` |

4. Add **Response** with status `200` and header `Content-Type` set to `application/json`. Enter `body('GetEmails')` via **fx** in **Body**. Return the entire object once, outside any **Apply to each** loop.
5. In each step’s settings, enable [Secure Inputs and Secure Outputs](https://learn.microsoft.com/en-us/power-automate/guidance/coding-guidelines/use-secure-inputs-outputs-triggers) where available to protect run history. Save and copy the trigger’s HTTP POST URL. Keep the URL private. Store the client secret only in the EnGenie profile.

## Connect and verify

1. Place a harmless test email with a small PDF in the selected folder. In EnGenie, choose **New knowledge base → Outlook Mailbox**. Keep access private for the first test.
2. Paste the flow URL. Select bodies, attachments, or both. Choose 1–3,650 days of history and a sync interval from five minutes to daily. Optionally enter an exact sender address or `@example.com` and a subject substring.
3. Test the connection. The preview samples one message under 200 KB before applying local filters. A successful connection can show zero matches. Save with scheduled sync enabled to import the full selection. Check the first run and the indexed documents. Email filters apply in EnGenie after the flow returns data. Keep the mailbox and folder fixed in Power Automate and review KB sharing before granting access.

To test the HTTP contract separately, use an authenticated POST from the allowed application. Replace the example [received date](https://learn.microsoft.com/en-us/graph/search-query-parameter) with a day containing test mail.

```json
{"searchQuery":"received:12/11/2026","top":10,"includeAttachments":true}
```

Expect a JSON object with a `value` array. An empty array means the flow returned no matching messages.

## Route one Outlook library through a Mac network interface

To use a specific network on macOS while a VPN is active, set `FOS_OUTLOOK_DIRECT_KB_ID` to the library's UUID with hyphens and `FOS_OUTLOOK_DIRECT_INTERFACE` to its physical interface (for example, `en1`) in the host's private `.env`. Restart the sync scheduler and web process after changing these values. Clear both values and restart to restore system routing.

Each sync reads the interface's current IPv4 address and binds that library's Entra token and Power Automate requests to it. Microsoft can see the local network's public IP. DNS still uses the system resolver. The sync reports an error if the interface is unavailable. Other libraries and connection previews keep their usual routes.

## Group messages in the tracker

**One record per thread** is the default for a new Outlook library. The first matching message names the record. Later matching messages and supported attachments join the same record using the [Outlook conversation ID](https://learn.microsoft.com/en-us/connectors/office365/#graphclientreceivemessage) returned by Get emails (V3). Messages without a usable conversation ID get their own record. Equal subjects alone never merge messages. Only mail returned by the selected folder and matching the filters is included. Sent Items are outside an Inbox flow.

When body sync is enabled, each thread keeps **one TXT** in received order. New replies extend the report. If Outlook returns an edited message with the same message ID, its section is replaced. An unchanged message adds nothing. Each message includes its original quoted text. Attachments, including TXT attachments, and manually added files stay separate in the same record.

When sync next sees a message in an older thread, it combines the previously synced bodies with the new ones. The old reports remain available until the combined TXT finishes indexing. Use **Sync now** to revisit threads within the configured history range. Paused and excluded files are skipped.

**One record per email** groups each message with its own attachments. **Separate bodies and attachments** keeps individual documents without automatically creating tracker records. Older libraries keep this behavior. Choose grouping when creating the library.

Both grouped modes enable the tracker. Open a row to see the sources. The documents are individually searchable. Configuring extraction fields starts AI processing on ready records. Replies update the same record, preserving accepted values for review if the AI proposes changes. A repeated sync of unchanged messages leaves the record alone.

## Troubleshooting

- **401 or 403** — Verify the tenant, enterprise application object ID, Entra secret expiry, and Outlook account’s access to the chosen mailbox.
- **Email downloaded but indexing failed** — Check connectivity from the EnGenie host to the configured embedding and OCR services. After restoring them, open Outlook sync activity and choose **Retry indexing only**. This queues local copies again without downloading mail, changing the sync schedule or reviving paused or excluded files.
- **Missing attachments** — Check the Include Attachments expression. Inline images are skipped. Test with a supported file attached directly to the message.
- **Incomplete results** — Check the Top expression. The default is 10. EnGenie checks the response size before downloading when the flow supplies a Content-Length header. Large or interrupted requests split by date, then by [message size in bytes](https://learn.microsoft.com/en-us/graph/search-query-parameter). Attachment searches initially request up to 25 messages. A full batch triggers a narrower query, so 25 is not a limit on the sync. A single message can be larger than the small-batch target. If a range still exceeds the transfer limit or the connector’s 1,000-message ceiling after splitting, the run fails and keeps the previous sync checkpoint. Already imported messages are deduplicated on retry. Use a narrower mailbox folder. [Power Automate limits](https://learn.microsoft.com/en-us/power-automate/limits-and-config) also apply to the whole response, including encoded attachments. For large batches, try body-only sync or a smaller folder.
