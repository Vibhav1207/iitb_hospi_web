/* Add to the existing bound project. Install drMonitor as a time trigger.
 * DR_ADMIN_EMAILS and DR_OPERATOR_EMAILS are comma-separated Script Properties.
 * Keep the script project editable only by trusted administrators.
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

function drProtect(sheet, operators) {
  var entries = sheet.getProtections(SpreadsheetApp.ProtectionType.SHEET);
  var protection = entries.length ? entries[0] : sheet.protect();
  protection.setWarningOnly(false);
  var admin = drPeople('DR_ADMIN_EMAILS');
  if (!admin.length) throw Error('Set DR_ADMIN_EMAILS first');
  var allowed = admin.concat(operators ? drPeople('DR_OPERATOR_EMAILS') : []);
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
    drProtect(sheet, false);
    sheet.appendRow(headers);
  }
  return sheet;
}

function drControl(message) {
  var sheet = drTab('DR Control',['Observed at','Status']);
  if (sheet.getRange('B2').getValue() !== message)
    sheet.getRange('A2:B2').setValues([[new Date(),message]]);
}

function drPost(body) {
  var props = PropertiesService.getScriptProperties();
  var url = props.getProperty('WEBHOOK_URL') || '';
  if (!/^https:\/\/[^/]+\/api\/webhooks\/sheets-edit$/.test(url)) throw Error('Invalid WEBHOOK_URL');
  var res = UrlFetchApp.fetch(url.replace(/sheets-edit$/,'recovery-monitor'), {
    method:'post', contentType:'application/json', followRedirects:false,
    headers:{Authorization:'Bearer '+props.getProperty('SHEETS_WEBHOOK_SECRET')},
    payload:JSON.stringify(body), muteHttpExceptions:true
  });
  if (res.getResponseCode() !== 200) throw Error('Recovery monitor HTTP '+res.getResponseCode());
  var data = JSON.parse(res.getContentText());
  if (data.ok !== true) throw Error('Invalid recovery response');
  return data;
}

var drHeaders = ['Hostel Name','Room Number','Mem 1','Mem 2','Mem 3','Mem 4','Mem 5','Confirm Delete'];
function drRows(sheet) {
  return sheet.getDataRange().getDisplayValues().slice(1).filter(function (row) { return row.some(String); });
}

function drSnapshot(gen, actor) {
  var book = SpreadsheetApp.getActive();
  var journal = drTab('DR Journal '+gen,['Operation ID','Time','Operator','Generation','Room key','Previous','New','Operation']);
  var sheet = book.getSheetByName('DR Inventory '+gen);
  var old = new Map();
  drRows(journal).forEach(function (r) {
    if (r[6]) old.set(r[4],r[6]); else old.delete(r[4]);
  });
  var current = new Map();
  var rows = drRows(sheet);
  drValidate(gen,rows);
  rows.forEach(function (r) {
    r[1] = String(r[1] == null ? '' : r[1]).trim();
    if (!r[0] || !r[1]) throw Error('Every manual row requires a hostel and room identifier');
    var key = JSON.stringify([r[0],String(r[1]).trim()]);
    if (current.has(key)) throw Error('Duplicate room '+key);
    current.set(key,JSON.stringify(r.slice(0,8)));
  });
  var before = new Map(), after = new Set(), deletes = new Set();
  old.forEach(function(v,k) { JSON.parse(v).slice(2,7).filter(String).forEach(function(pid) {
    var keys = before.get(pid) || new Set(); keys.add(k); before.set(pid,keys);
  }); });
  current.forEach(function(v,k) { var row = JSON.parse(v);
    row.slice(2,7).filter(String).forEach(function(pid){after.add(pid);});
    if (String(row[7]).toUpperCase()==='DELETE') deletes.add(k);
  });
  before.forEach(function(keys,pid) {
    if (!after.has(pid) && Array.from(keys).some(function(k){return !deletes.has(k);}))
      throw Error('Incomplete transfer for '+pid+'. Keep original beds or explicitly confirm DELETE.');
  });
  var events = [];
  new Set(Array.from(current.keys()).concat(Array.from(old.keys()))).forEach(function (key) {
    var previous = old.get(key) || '', next = current.get(key) || '';
    if (previous !== next) events.push([Utilities.getUuid(),new Date(),actor || '',gen,key,previous,next,
      next ? (previous ? 'edit' : 'add') : 'missing row']);
  });
  if (events.length) {
    drEnsureRows(journal,journal.getLastRow()+events.length);
    journal.getRange(journal.getLastRow()+1,1,events.length,8).setValues(events);
  }
  if (events.length && propsPhase() === 'ACTIVE') drControl('Accepted manual revision '+events[events.length-1][0]+' in generation '+gen);
  return rows.map(function (row) {
    var record = {};
    drHeaders.forEach(function (h,i) { record[h] = row[i] || ''; });
    return record;
  });
}

function drMonitor() {
  drLocked(function () {
    var props = PropertiesService.getDocumentProperties();
    var gen = Number(props.getProperty('dr_generation'));
    var phase = props.getProperty('dr_phase');
    var body = {};
    if (phase === 'ACTIVE' || phase === 'SEALED') {
      var rows = drSnapshot(gen,'');
      if (phase === 'SEALED') body = {action:'sealed',generation:gen,rows:rows,
        journal:drRows(SpreadsheetApp.getActive().getSheetByName('DR Journal '+gen))};
    }
    var data;
    try { data = drPost(body); }
    catch (err) {
      var n = Number(props.getProperty('dr_failures') || 0)+1;
      props.setProperty('dr_failures',String(n));
      if (n >= 3) drControl(phase === 'ACTIVE' ? 'Manual authority active for generation '+gen :
        'Backend or database unreachable. Prepare manual staffing. Inventory and authority require verification.');
      if (n < 3 || phase === 'ACTIVE' || phase === 'SEALED') return;
      data = drFenceWithoutRender();
      if (!data || data.ok !== true || data.mode !== 'MANUAL_SHEETS') return;
    }
    var failed = Number(props.getProperty('dr_failures') || 0);
    props.setProperty('dr_failures','0');
    if (data.mode === 'MANUAL_SHEETS') {
      if (gen !== data.generation || !phase) {
        var sheet = drTab('DR Inventory '+data.generation,drHeaders);
        drProtect(sheet,false);

        if (!data.census) throw Error('Missing verified room and group census');
        drReference('DR Rooms '+data.generation,['Hostel','Room','Gender','Beds','Ready'],data.census.rooms);
        drReference('DR Groups '+data.generation,['Payment ID','Males','Females','Leader'],data.census.groups);
        props.setProperty('dr_only_ready',String(data.census.ready));
        var initial = data.base.map(function (r) {
          var row = r.slice(); row[1] = String(row[1]);
          while(row.length < 8) row.push(''); return row;
        });
        var existing = drRows(sheet);
        if (existing.length && JSON.stringify(existing.map(function(r){return r.slice(0,8);})) !==
            JSON.stringify(initial.map(function(r){return r.map(String);})))
          throw Error('Existing manual inventory differs from the prepared database snapshot');
        drEnsureRows(sheet,initial.length+1);
        if (initial.length && !existing.length) {
          sheet.getRange(2,2,initial.length,1).setNumberFormat('@');
          sheet.getRange(2,1,initial.length,8).setValues(initial);
        }
        drSnapshot(data.generation,'database');
        props.setProperties({dr_generation:String(data.generation),dr_phase:'PREPARED'});
        drControl('Database fenced. Administrator must verify inventory and activate generation '+data.generation);
      } else if (phase === 'ACTIVE' && failed >= 3) {
        drSealLocked(gen);
      }
    } else {
      if (phase === 'ACTIVE') throw Error('Authority mismatch. Stop manual entries and contact administrator');
      props.setProperty('dr_phase','');
      drControl(data.mode === 'NORMAL' ? 'NORMAL. Automatic counters active.' :
        data.mode + '. Keep manual allotments closed. Avoid changing room configuration.');
    }
  });
}

function drAdminConfirm(prompt) {
  var email = Session.getActiveUser().getEmail().toLowerCase();
  if (!email || drPeople('DR_ADMIN_EMAILS').indexOf(email)<0) throw Error('Administrator identity required');
  var ui = SpreadsheetApp.getUi();
  return ui.alert(prompt,ui.ButtonSet.YES_NO) === ui.Button.YES;
}

function drActivateManual() {
  if (!drAdminConfirm('Confirm physical room availability, group eligibility and committed occupancy for this fenced inventory?')) return;
  drLocked(function () {
    var props = PropertiesService.getDocumentProperties();
    if (props.getProperty('dr_phase') !== 'PREPARED') throw Error('A database fence is required');
    var gen = props.getProperty('dr_generation');
    props.setProperty('dr_phase','ACTIVE');
    drProtect(SpreadsheetApp.getActive().getSheetByName('DR Inventory '+gen),true);
    drControl('Manual authority active. Enter allocations only in DR Inventory '+gen);
  });
}

function drSealLocked(gen) {
  drProtect(SpreadsheetApp.getActive().getSheetByName('DR Inventory '+gen),false);
  SpreadsheetApp.flush();
  drSnapshot(gen,Session.getActiveUser().getEmail());
  PropertiesService.getDocumentProperties().setProperty('dr_phase','SEALED');
  drControl('Manual inventory sealed. Waiting for database reconciliation.');
}

function drSealManual() {
  if (!drAdminConfirm('Stop manual entries and seal the current inventory for recovery?')) return;
  drLocked(function () {
    var props = PropertiesService.getDocumentProperties();
    if (['ACTIVE','PREPARED','SEALED'].indexOf(props.getProperty('dr_phase'))<0) throw Error('No manual session');
    drSealLocked(props.getProperty('dr_generation'));
  });
}

function drRecordEdit(e) {
  var name = e.range.getSheet().getName();
  if (!/^DR (Inventory |Journal |Rooms |Groups |Control)/.test(name)) return false;
  var props = PropertiesService.getDocumentProperties();
  var gen = props.getProperty('dr_generation');
  if (name === 'DR Inventory '+gen && props.getProperty('dr_phase') === 'ACTIVE')
    drLocked(function () {
      try { drSnapshot(gen,e.user ? e.user.getEmail() : ''); }
      catch (error) { drControl('Draft rejected: '+error.message+'. Correct the inventory before issuing keys.'); throw error; }
    });
  return true;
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

function propsPhase() {
  return PropertiesService.getDocumentProperties().getProperty('dr_phase');
}

function drEnsureRows(sheet,needed) {
  var available = sheet.getMaxRows();
  if (needed > available) sheet.insertRowsAfter(available,needed-available);
}

function drReference(name,headers,data) {
  var sheet = drTab(name,headers);
  if (data.length) {
    drEnsureRows(sheet,data.length+1);
    if (headers[1] === 'Room') sheet.getRange(2,2,data.length,1).setNumberFormat('@');
    sheet.getRange(2,1,data.length,headers.length).setValues(data.map(function(r) {
      return r.map(function(v) {return v == null ? '' : v;});
    }));
  }
}

function drValidate(gen,rows) {
  var book = SpreadsheetApp.getActive();
  var rooms = new Map(), leaders = new Map(), limits = new Map(), used = new Map(), seen = new Set();
  drRows(book.getSheetByName('DR Rooms '+gen)).forEach(function(r) {rooms.set(JSON.stringify([r[0],String(r[1]).trim()]),r);});
  drRows(book.getSheetByName('DR Groups '+gen)).forEach(function(r) {
    var root = r[3] || r[0], counts = limits.get(root) || [0,0];
    leaders.set(r[0],root);
    limits.set(root,[counts[0]+Number(r[1]),counts[1]+Number(r[2])]);
  });
  rows.forEach(function(r) {
    var key = JSON.stringify([r[0],String(r[1]).trim()]), room = rooms.get(key);
    var members = r.slice(2,7).filter(String);
    if (!room || seen.has(key)) throw Error('Unknown or duplicate room '+key);
    seen.add(key);
    if (members.length > Number(room[3]) || (members.length && String(room[4]).toLowerCase()!=='true'))
      throw Error('Ineligible or overbooked room '+key);
    if (r[7] && (String(r[7]).trim().toUpperCase()!=='DELETE' || members.length))
      throw Error('DELETE requires an empty room row');
    members.forEach(function(pid) {
      if (!leaders.has(pid)) throw Error('Unknown payment ID '+pid);
      var leader = leaders.get(pid), counts = used.get(leader) || [0,0];
      counts[room[2]==='Boys' ? 0 : 1]++;
      used.set(leader,counts);
    });
  });
  used.forEach(function(counts,leader) {
    var max = limits.get(leader);
    if (counts[0]!==max[0] || counts[1]!==max[1]) throw Error('Incorrect gender or bed count for '+leader);
  });
}
