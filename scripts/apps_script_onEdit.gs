/**
 * Techfest Hospitality — Google Apps Script onEdit Webhook
 *
 * Script Properties:
 * WEBHOOK_URL = https://iitb-hospi-web.onrender.com/api/webhooks/sheets-edit
 * SHEETS_WEBHOOK_SECRET = Same secret as Render
 *
 * Trigger:
 * Function: onSheetEdit
 * Event source: From spreadsheet
 * Event type: On edit
 */

function onSheetEdit(e) {
  if (!e || !e.range) return;

  var tStart = Date.now();
  var sheet = e.range.getSheet();
  var tabName = sheet.getName();

  // Ignore backend-generated output tabs
  if (tabName === "Allotments" || tabName === "Allotted Rooms") {
    return;
  }

  var startRow = e.range.getRow();
  var numRows = e.range.getNumRows();

  // Ignore header-only edits
  if (startRow <= 1 && numRows <= 1) return;

  if (startRow === 1) {
    startRow = 2;
    numRows = Math.max(0, numRows - 1);
  }

  if (numRows <= 0) return;

  // Large edits are handled by reconciliation
  if (numRows > 50) {
    console.warn("Bulk edit skipped: " + numRows + " rows");
    return;
  }

  var lastCol = sheet.getLastColumn();
  if (lastCol <= 0) return;

  var headers = sheet
    .getRange(1, 1, 1, lastCol)
    .getValues()[0];

  var syncStatusCol = 0;
  var roomCol = 0;
  for (var c = 0; c < headers.length; c++) {
    var hLower = String(headers[c] || "").trim().toLowerCase();
    if (hLower === "sync status") syncStatusCol = c + 1;
    if (hLower === "room number" || hLower === "room no") roomCol = c + 1;
  }

  // Loop prevention: ignore edits strictly to the backend-managed Sync Status column
  if (
    syncStatusCol > 0 &&
    e.range.getColumn() === syncStatusCol &&
    e.range.getNumColumns() === 1
  ) {
    return;
  }

  var values = sheet
    .getRange(startRow, 1, numRows, lastCol)
    .getValues();
  var tReadEnd = Date.now();

  // Load webhook configuration
  var props = PropertiesService.getScriptProperties();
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

  var payloadObj = {
    spreadsheet_id: e.source.getId(),
    tab: tabName,
    headers: headers,
    rows: values,
    edited_at_ms: Date.now()
  };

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

  var response = UrlFetchApp.fetch(url, {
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

  var status = response.getResponseCode();
  var duration = Date.now() - startTime;

  // Detect failed webhook requests
  if (status < 200 || status >= 300) {
    throw new Error(
      "Webhook failed: HTTP " + status +
      " | Tab: " + tabName +
      " | Duration: " + duration + " ms"
    );
  }

  // Write per-room Sync Status ("Safe to edit", "Synced", or "Error: ...") back to the Sheet
  var tWriteStart = Date.now();
  if (syncStatusCol > 0) {
    try {
      var resData = JSON.parse(response.getContentText() || "{}");
      if (resData && Array.isArray(resData.statuses) && resData.statuses.length > 0) {
        var statusByRoom = {};
        for (var s = 0; s < resData.statuses.length; s++) {
          var item = resData.statuses[s];
          if (item && item.room !== undefined && item.sync_status !== undefined) {
            statusByRoom[String(item.room).trim()] = String(item.sync_status);
          }
        }
        for (var i = 0; i < values.length; i++) {
          var rmKey = roomCol > 0 ? String(values[i][roomCol - 1]).trim() : "";
          if (rmKey && statusByRoom[rmKey] !== undefined) {
            var nextStatus = statusByRoom[rmKey];
            if (String(values[i][syncStatusCol - 1] || "").trim() !== nextStatus) {
              sheet.getRange(startRow + i, syncStatusCol).setValue(nextStatus);
            }
          }
        }
      }
    } catch (parseErr) {
      console.warn("Could not parse Sync Status from webhook response: " + parseErr);
    }
  }
  var tWriteEnd = Date.now();

  // Log successful synchronization request with stage breakdown (no PII)
  console.log(
    "Webhook successful" +
    " | HTTP: " + status +
    " | Tab: " + tabName +
    " | Rows: " + numRows +
    " | Read: " + (tReadEnd - tStart) + " ms" +
    " | Webhook: " + duration + " ms" +
    " | WriteStatus: " + (tWriteEnd - tWriteStart) + " ms" +
    " | Total: " + (tWriteEnd - tStart) + " ms"
  );
}

/**
 * Installable On change trigger for automatic discovery of newly created/duplicated hostel tabs.
 * Trigger setup: Function: onSheetChange | Event source: From spreadsheet | Event type: On change
 */
function onSheetChange(e) {
  if (!e) return;
  var ct = String(e.changeType || "").toUpperCase();
  if (ct !== "INSERT_GRID" && ct !== "OTHER") return;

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

  var res = UrlFetchApp.fetch(url, {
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
  console.log("onSheetChange(" + ct + ") -> HTTP " + res.getResponseCode());
}