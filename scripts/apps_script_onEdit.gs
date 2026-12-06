/**
 * Techfest Hospitality — Installable Google Apps Script onEdit Webhook
 *
 * Setup (when approved for deployment):
 * 1. Open Master Google Sheet -> Extensions -> Apps Script.
 * 2. Paste this script.
 * 3. In Project Settings -> Script Properties, set:
 *      WEBHOOK_URL = https://iitb-hospi-web.onrender.com/api/webhooks/sheets-edit
 *      SHEETS_WEBHOOK_SECRET = <same secret as Render SHEETS_WEBHOOK_SECRET>
 * 4. Triggers -> Add Trigger -> onSheetEdit -> From spreadsheet -> On edit.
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
  if (startRow <= 1 && numRows <= 1) return; // Header-only edit
  if (startRow === 1) {
    startRow = 2;
    numRows = Math.max(0, numRows - 1);
  }
  if (numRows <= 0 || numRows > 50) {
    // Bulk pastes > 50 rows are handled by reconciliation / pre-allot sync
    return;
  }

  var lastCol = sheet.getLastColumn();
  if (lastCol <= 0) return;

  var headers = sheet.getRange(1, 1, 1, lastCol).getValues()[0];
  var values = sheet.getRange(startRow, 1, numRows, lastCol).getValues();

  var props = PropertiesService.getScriptProperties();
  var url = props.getProperty("WEBHOOK_URL");
  var secret = props.getProperty("SHEETS_WEBHOOK_SECRET");
  if (!url || !secret) return;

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
  var sigBytes = Utilities.computeHmacSha256Signature(sigInput, secret);
  var sigHex = sigBytes
    .map(function (b) {
      var v = (b < 0 ? b + 256 : b).toString(16);
      return v.length === 1 ? "0" + v : v;
    })
    .join("");

  UrlFetchApp.fetch(url, {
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
}
