# Protecting the Google Sheet log

The repository is public and older commits contain the Apps Script web-app URL. Anyone who has that URL can post rows to the log sheet. Two steps close this.

## 1. Require a shared secret

In the Apps Script project, open Project Settings, Script properties, and add `INGEST_SECRET` with a long random value. Then make `doPost` check it:

```javascript
function doPost(e) {
  const data = JSON.parse(e.postData.contents);
  const expected = PropertiesService.getScriptProperties().getProperty('INGEST_SECRET');
  if (expected && data.secret !== expected) {
    return ContentService.createTextOutput(JSON.stringify({ ok: false, error: 'forbidden' }))
      .setMimeType(ContentService.MimeType.JSON);
  }

  // ... your existing code that appends the row. Each request now also carries:
  //   data.camera_id, and data.file_url, data.filename, data.timestamp, data.enclosure as before.

  return ContentService.createTextOutput(JSON.stringify({ ok: true }))
    .setMimeType(ContentService.MimeType.JSON);
}
```

Put the same value in each camera's private config on the Pi as `"apps_script_secret"`. The agent sends it in the request body, never on the command line. An agent treats `{"ok": false}` as a failure and retries, so a wrong secret shows up as `pending` rows rather than silent loss.

## 2. Replace the leaked URL

Deploy the script as a **new deployment** (Deploy, New deployment, Web app). That gives a new URL. Put it in the camera configs as `apps_script_url`, then archive the old deployment so the URL in git history stops working. The new URL is never committed: it lives only in the private `cameras/*.json` files on the Pi.

## Optional: a camera column

The agent now sends `camera_id`. Add a column for it in the sheet and write `data.camera_id` in `doPost`, so rows from `cam1` and `cam2` can be told apart.
