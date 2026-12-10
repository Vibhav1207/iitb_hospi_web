/* Techfest Hospitality — disaster recovery helpers (bound to the master spreadsheet).
 *
 * Script Properties (Project Settings → Script properties):
 *   WEBHOOK_URL            https://<host>/api/webhooks/sheets-edit
 *   SHEETS_WEBHOOK_SECRET  same value as Render
 *   ALLOC_TAB_NAME         optional, default "Allocations"
 *   DR_ADMIN_EMAILS        comma-separated administrator Google accounts
 *   DR_OPERATOR_EMAILS     legacy setting, no longer read
 *   DR_SUPABASE_URL        https://<project>.supabase.co   (no path)
 *   DR_PUBLISHABLE_KEY     Supabase anon / publishable key
 *   DR_FENCE_CAPABILITY    long random secret, provisioned once with
 *                          SELECT public.dr_provision_capability('<value>');
 *
 * Triggers:
 *   onSheetEdit   From spreadsheet / On edit
 *   onSheetChange From spreadsheet / On change
 *   drMonitor     Time-driven / Minutes timer / every 1 minute
 *   drFlushWebhooks Time-driven / Minutes timer / every 1 minute
 *
 * The capability is never written to a sheet, a log or a cell. Only its SHA-256
 * hash is stored in PostgreSQL (public.dr_monitor.token_hash).
 */

function drPeople(key) {
  return (PropertiesService.getScriptProperties().getProperty(key) || '').toLowerCase()
    .split(',').map(function (v) { return v.trim(); }).filter(String);
}

function drLocked(fn) {
  var lock = LockService.getDocumentLock();
  if (!lock.tryLock(5000)) return;
  try { return fn(); } finally { lock.releaseLock(); }
}

function drProtect(sheet) {
  var entries = sheet.getProtections(SpreadsheetApp.ProtectionType.SHEET);
  var protection = entries.length ? entries[0] : sheet.protect();
  protection.setWarningOnly(false);
  var admin = drPeople('DR_ADMIN_EMAILS');
  if (!admin.length) throw Error('Set DR_ADMIN_EMAILS first');
  var allowed = admin;
  protection.addEditors(allowed);
  protection.getEditors().forEach(function (editor) {
    if (allowed.indexOf(editor.getEmail().toLowerCase()) < 0) protection.removeEditor(editor);
  });
  if (protection.canDomainEdit()) protection.setDomainEdit(false);
  protection.setUnprotectedRanges([]);
}

function drTab(name, headers) {
  var book = SpreadsheetApp.getActive();
  var sheet = book.getSheetByName(name);
  if (!sheet) {
    sheet = book.insertSheet(name);
    drProtect(sheet);
    sheet.appendRow(headers);
  }
  return sheet;
}

function drControl(message) {
  var sheet = drTab('DR Control',['Observed at','Status']);
  if (sheet.getRange('B2').getValue() !== message)
    sheet.getRange('A2:B2').setValues([[new Date(),message]]);
}

function drPost(body, operationId) {
  var props = PropertiesService.getScriptProperties();
  var url = props.getProperty('WEBHOOK_URL') || '';
  if (!/^https:\/\/[^/]+\/api\/webhooks\/sheets-edit$/.test(url)) throw Error('Invalid WEBHOOK_URL');
  var headers = {Authorization:'Bearer '+props.getProperty('SHEETS_WEBHOOK_SECRET')};
  if (operationId) headers['X-Operation-ID'] = operationId;
  var res = UrlFetchApp.fetch(url.replace(/sheets-edit$/,'recovery-monitor'), {
    method:'post', contentType:'application/json', followRedirects:false,
    headers:headers, payload:JSON.stringify(body), muteHttpExceptions:true
  });
  if (res.getResponseCode() !== 200) throw Error('Recovery monitor HTTP '+res.getResponseCode());
  var data = JSON.parse(res.getContentText());
  if (data.ok !== true) throw Error('Invalid recovery response');
  return data;
}

var drHeaders = ['Hostel Name','Room Number','Mem 1','Mem 2','Mem 3','Mem 4','Mem 5','Confirm Delete'];
function drCacheCensus(data) {
  if (!data || !data.census) return;
  var stamp = data.generation;
  drReference('DR Rooms '+stamp,['Hostel','Room','Gender','Beds','Ready'],data.census.rooms);
  drReference('DR Groups '+stamp,['Payment ID','Males','Females','Leader'],data.census.groups);
  // The committed snapshot remains in PostgreSQL. Store only its reference here.
  PropertiesService.getDocumentProperties().setProperty('dr_census_ref',String(stamp));
}

// Preserve the existing reference export and trigger contract until the backup
// client's transport is confirmed. Only the client can submit its sealed journal.
function drMonitor() {
  drLocked(function () {
    var props = PropertiesService.getDocumentProperties();
    var data;
    try {
      data = drPost({known_generation: Number(props.getProperty('dr_census_ref') || 0)});
    } catch (error) {
      var failures = Number(props.getProperty('dr_failures') || 0) + 1;
      props.setProperty('dr_failures',String(failures));
      if (failures >= 3) drControl('Backend or database unreachable. Backup allocation requires a verified grant.');
      return;
    }
    props.setProperty('dr_failures','0');
    if (data.mode === 'MANUAL_SHEETS' && data.census) {
      var sheet = drTab('DR Inventory '+data.generation,drHeaders);
      if (sheet.getLastRow() === 1 && data.base.length) {
        drReference(sheet.getName(),drHeaders,data.base.map(function (row) {
          return row.concat(Array(drHeaders.length-row.length).fill(''));
        }));
      }
      drCacheCensus(data);
    }
    drControl(data.mode === 'MANUAL_SHEETS' ?
      'Main allocation fenced. Verify backup grant for generation '+data.generation : data.mode);
  });
}

function drRecordEdit(e) {
  // Historical and integration worksheets are not staff allocation inputs.
  return /^DR (Inventory |Journal |Rooms |Groups |Control|Local |Webhook Queue)/.test(e.range.getSheet().getName());
}

function drFenceWithoutRender() {
  var props = PropertiesService.getScriptProperties();
  var url = props.getProperty('DR_SUPABASE_URL');
  if (!url) return null;
  if (!/^https:\/\/[a-z0-9-]+\.supabase\.co$/.test(url)) throw Error('Expected Supabase project origin');
  var res = UrlFetchApp.fetch(url+'/rest/v1/rpc/dr_prepare_manual',{
    method:'post', contentType:'application/json', followRedirects:false, muteHttpExceptions:true,
    headers:{apikey:props.getProperty('DR_PUBLISHABLE_KEY')},
    payload:JSON.stringify({capability:props.getProperty('DR_FENCE_CAPABILITY')})
  });
  return res.getResponseCode() === 200 ? JSON.parse(res.getContentText()) : null;
}

/* ---------- B4: durable webhook queue ---------- */

function drQueueWebhook(payload, error) {
  var sheet = drTab('DR Webhook Queue',['Operation ID','Created','Tab','Payload','Attempts','Last Error','Status']);
  var op = payload.operation_id || Utilities.getUuid();
  payload.operation_id = op;
  sheet.appendRow([op,new Date(),payload.tab || '',JSON.stringify(payload),1,String(error || '').slice(0,300),'PENDING']);
  return op;
}

function drFlushWebhooks() {
  drLocked(function () {
    var sheet = SpreadsheetApp.getActive().getSheetByName('DR Webhook Queue');
    if (!sheet) return;
    var values = sheet.getDataRange().getValues();
    var props = PropertiesService.getScriptProperties();
    var url = props.getProperty('WEBHOOK_URL');
    var secret = props.getProperty('SHEETS_WEBHOOK_SECRET');
    if (!url || !secret) return;
    var sent = 0;
    for (var i = 1; i < values.length && sent < 20; i++) {
      if (String(values[i][6]) !== 'PENDING') continue;
      var payload = JSON.parse(values[i][3]);
      var ts = Math.floor(Date.now()/1000).toString();
      var nonce = Utilities.getUuid();
      var raw = JSON.stringify(payload);
      var sig = Utilities.computeHmacSha256Signature(ts+'.'+nonce+'.'+raw, secret)
        .map(function (b) { var v = (b < 0 ? b + 256 : b).toString(16); return v.length === 1 ? '0'+v : v; }).join('');
      var res, code;
      try { res = UrlFetchApp.fetch(url, {
        method:'post', contentType:'application/json', payload:raw, muteHttpExceptions:true,
        headers:{'X-Webhook-Timestamp':ts,'X-Webhook-Nonce':nonce,'X-Webhook-Signature':sig,
                 'X-Operation-ID':String(values[i][0])}
      });
        code = res.getResponseCode();
      } catch (err) { code = 0; }
      var accepted = false;
      if (code >= 200 && code < 300) {
        try { accepted = JSON.parse(res.getContentText()).ok === true; } catch (err) {}
      }
      if (accepted) {
        sheet.getRange(i+1,7).setValue('DONE');
        sent++;
      } else {
        var attempts = Number(values[i][4] || 0) + 1;
        sheet.getRange(i+1,5).setValue(attempts);
        sheet.getRange(i+1,6).setValue('HTTP '+code);
        if (attempts >= 20) {
          sheet.getRange(i+1,7).setValue('FAILED');
          drControl('Webhook queue has a permanent failure. Inspect DR Webhook Queue row '+(i+1)+'.');
        }
        break; // preserve ordering: stop on the first failure
      }
    }
  });
}

function drEnsureRows(sheet,needed) {
  var available = sheet.getMaxRows();
  if (needed > available) sheet.insertRowsAfter(available,needed-available);
}

function drReference(name,headers,data) {
  var sheet = drTab(name,headers);
  if (data.length) {
    drEnsureRows(sheet,data.length+1);
    sheet.getRange(2,1,data.length,headers.length).setValues(data.map(function(r) {
      return r.map(function(v) {return v == null ? '' : v;});
    }));
  }
}
