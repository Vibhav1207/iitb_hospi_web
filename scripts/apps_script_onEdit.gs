/**
 * Techfest Hospitality — Google Apps Script onEdit Webhook
 *
 * Script Properties:
 * WEBHOOK_URL = https://iitb-hospi-web.onrender.com/api/webhooks/sheets-edit
 * SHEETS_WEBHOOK_SECRET = Same secret as Render
 * ALLOC_TAB_NAME = Optional. Master allocation worksheet title (default "Allocations").
 *                  "Allotments" is also recognised, so either name works.
 *
 * Trigger:
 * Function: onSheetEdit
 * Event source: From spreadsheet
 * Event type: On edit
 */

function onSheetEdit(e) {
  if (!e || !e.range) return;
  if (typeof drRecordEdit === "function" && drRecordEdit(e)) return;

  var tStart = Date.now();
  var sheet = e.range.getSheet();
  var tabName = sheet.getName();

  var tabLower = String(tabName || "").trim().toLowerCase();
  if (tabLower === "allotted rooms" || tabLower === "manual" || tabLower === "fill order") {
    return;
  }

  // Skip no-op single-cell edits where value did not change
  if (
    e.range.getNumRows() === 1 &&
    e.range.getNumColumns() === 1 &&
    e.oldValue !== undefined &&
    e.value !== undefined &&
    String(e.oldValue) === String(e.value)
  ) {
    return;
  }

  var startRow = e.range.getRow();
  var numRows = e.range.getNumRows();

  // The master allocation worksheet is an editor, not a backend-only output tab.
  // Manual transfers (cut/paste, room changes, bulk moves) must reach the backend.
  var props = PropertiesService.getScriptProperties();
  var configuredAllocTab = String(props.getProperty("ALLOC_TAB_NAME") || "Allocations").trim();
  var allocTabNames = [configuredAllocTab, "Allocations", "Allotments"];
  var isAllocTab = false;
  for (var a = 0; a < allocTabNames.length; a++) {
    if (allocTabNames[a] && tabName === allocTabNames[a]) {
      isAllocTab = true;
      break;
    }
  }

  // Ignore header-only edits
  if (startRow <= 1 && numRows <= 1) return;

  if (startRow === 1) {
    startRow = 2;
    numRows = Math.max(0, numRows - 1);
  }

  if (numRows <= 0) return;

  // Room tabs are reconciled from a full read for large edits. The allocation
  // worksheet is always sent because the backend re-reads the complete tab and
  // safely compares it with the committed allocation state.
  if (numRows > 50 && !isAllocTab) {
    console.warn("Bulk edit skipped: " + numRows + " rows | Tab: " + tabName);
    return;
  }

  var lastCol = sheet.getLastColumn();
  if (lastCol <= 0) return;

  var headers = sheet
    .getRange(1, 1, 1, lastCol)
    .getValues()[0];

  var values = sheet
    .getRange(startRow, 1, numRows, lastCol)
    .getValues();
  var tReadEnd = Date.now();

  // Load webhook configuration
  var url = props.getProperty("WEBHOOK_URL");
  var secret = props.getProperty("SHEETS_WEBHOOK_SECRET");

  if (!url || !secret) {
    throw new Error(
      "Missing WEBHOOK_URL or SHEETS_WEBHOOK_SECRET in Script Properties."
    );
  }

  // Generate timestamp and unique nonce
  var ts = Math.floor(Date.now() / 1000).toString();
  var nonce = Utilities.getUuid();
  var operationId = Utilities.getUuid();

  var payloadObj = {
    spreadsheet_id: e.source.getId(),
    tab: tabName,
    headers: headers,
    rows: values,
    edited_at_ms: Date.now(),
    operation_id: operationId
  };

  // The backend re-reads the full allocation worksheet for this tab, so a cut
  // whose paste has not landed yet cannot delete committed allocations. The
  // edited rows are still sent for observability and per-room statuses.

  var rawBody = JSON.stringify(payloadObj);
  var sigInput = ts + "." + nonce + "." + rawBody;

  // Generate HMAC-SHA256 signature
  var sigBytes = Utilities.computeHmacSha256Signature(
    sigInput,
    secret
  );

  var sigHex = sigBytes
    .map(function (b) {
      var v = (b < 0 ? b + 256 : b).toString(16);
      return v.length === 1 ? "0" + v : v;
    })
    .join("");

  // Send webhook to Render backend
  var startTime = Date.now();

  var response = null;
  var status = 0;
  // Allocation edits can be deferred when a concurrent allotment changed the
  // committed state while the full worksheet was being read. Retry the same
  // signed request briefly; the nonce is not consumed for a deferred attempt.
  for (var attempt = 0; attempt < 3; attempt++) {
    try { response = UrlFetchApp.fetch(url, {
      method: "post",
      contentType: "application/json",
      payload: rawBody,
      headers: {
        "X-Webhook-Timestamp": ts,
        "X-Webhook-Nonce": nonce,
        "X-Webhook-Signature": sigHex,
        "X-Operation-ID": operationId
      },
      muteHttpExceptions: true
    });
    status = response.getResponseCode();
    } catch (err) { status = 0; }
    if (isAllocTab && (status === 409 || status === 503) && attempt < 2) {
      Utilities.sleep(350 + attempt * 300);
      continue;
    }
    break;
  }
  var duration = Date.now() - startTime;

  // Detect failed webhook requests. B4: keep the event durably so drFlushWebhooks
  // can replay it with a fresh timestamp and nonce and the same operation id.
  if (!drWebhookAccepted(response)) {
    if (typeof drQueueWebhook === "function") {
      drQueueWebhook(payloadObj, "HTTP " + status);
      console.warn("Webhook queued for replay: HTTP " + status + " | Tab: " + tabName);
      return;
    }
    throw new Error(
      "Webhook failed: HTTP " + status +
      " | Tab: " + tabName +
      " | Duration: " + duration + " ms"
    );
  }

  // Log successful synchronization request with stage breakdown (no PII)
  console.log(
    "Webhook successful" +
    " | HTTP: " + status +
    " | Tab: " + tabName +
    " | Rows: " + numRows +
    " | Read: " + (tReadEnd - tStart) + " ms" +
    " | Webhook: " + duration + " ms" +
    " | Total: " + (Date.now() - tStart) + " ms"
  );
}

/**
 * Installable On change trigger for automatic discovery of newly created/duplicated hostel tabs.
 * Trigger setup: Function: onSheetChange | Event source: From spreadsheet | Event type: On change
 */
function onSheetChange(e) {
  if (!e) return;
  var ct = String(e.changeType || "").toUpperCase();
  if (ct !== "INSERT_GRID" && ct !== "REMOVE_GRID") return;

  var props = PropertiesService.getScriptProperties();
  var url = props.getProperty("WEBHOOK_URL");
  var secret = props.getProperty("SHEETS_WEBHOOK_SECRET");
  if (!url || !secret) return;

  var ts = Math.floor(Date.now() / 1000).toString();
  var nonce = Utilities.getUuid();
  var rawBody = JSON.stringify({
    spreadsheet_id: e.source ? e.source.getId() : "",
    action: "discover_tabs",
    edited_at_ms: Date.now()
  });
  var sigBytes = Utilities.computeHmacSha256Signature(ts + "." + nonce + "." + rawBody, secret);
  var sigHex = sigBytes.map(function (b) {
    var v = (b < 0 ? b + 256 : b).toString(16);
    return v.length === 1 ? "0" + v : v;
  }).join("");

  var res;
  try { res = UrlFetchApp.fetch(url, {
    method: "post",
    contentType: "application/json",
    payload: rawBody,
    headers: {
      "X-Webhook-Timestamp": ts,
      "X-Webhook-Nonce": nonce,
      "X-Webhook-Signature": sigHex
    },
    muteHttpExceptions: true
  });
  } catch (err) {}
  if (!drWebhookAccepted(res)) {
    if (typeof drQueueWebhook !== "function") throw Error("Discovery webhook failed");
    drQueueWebhook(JSON.parse(rawBody), "Discovery webhook failed");
  }
}
function drWebhookAccepted(response) {
  if (!response || response.getResponseCode() < 200 || response.getResponseCode() >= 300) return false;
  try { return JSON.parse(response.getContentText()).ok === true; }
  catch (err) { return false; }
}
