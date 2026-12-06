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

  var values = sheet
    .getRange(startRow, 1, numRows, lastCol)
    .getValues();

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

  // Log successful synchronization request
  console.log(
    "Webhook successful" +
    " | HTTP: " + status +
    " | Tab: " + tabName +
    " | Rows: " + numRows +
    " | Duration: " + duration + " ms"
  );
}