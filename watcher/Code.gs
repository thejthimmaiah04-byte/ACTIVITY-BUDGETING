/**
 * EthoGrid watcher. Runs on Google's servers, so it still works when the
 * Raspberry Pi, its power or its internet connection does not.
 *
 *  - emails every alert the Pi sends, at any hour
 *  - emails when a camera's heartbeat has been missing for 15 minutes
 *  - emails a summary at 08:00 every day
 *  - adds a row to this spreadsheet for every video, one tab per enclosure
 *
 * Lives inside the V-02 spreadsheet (Extensions > Apps Script), separate from
 * the V-01 image log script.
 * Project Settings > Script properties:
 *   ALERT_EMAILS   one or more addresses, separated by commas
 *   WATCH_SECRET   a long random value, the same as alerts_secret on the Pi
 * Then run setup() once. Full steps: docs/ALERTS.md
 */
const SILENT_MIN = 15;
const NO_PICTURE_MIN = 45;      // backstop, in case the Pi itself fails to report a fault
const REMIND_HOURS = 6;
const TZ = 'Asia/Kolkata';
const VIDEO_HEADERS = ['Timestamp', 'Enclosure', 'Camera', 'Filename', 'Link', 'Length (s)', 'Size (MB)'];

const props = () => PropertiesService.getScriptProperties();
const when = (ms) => Utilities.formatDate(new Date(ms), TZ, 'dd MMM yyyy HH:mm');

function setup() {
  if (!props().getProperty('WATCH_SECRET')) throw new Error('Set WATCH_SECRET first');
  sendMail('[EthoGrid] watcher is set up',
    'The watcher is running. You will get alerts at any hour and a summary at 08:00 every day.\n\n' +
    'If the 08:00 email ever fails to arrive, the watcher itself needs checking.');
  ScriptApp.getProjectTriggers().forEach((t) => ScriptApp.deleteTrigger(t));
  ScriptApp.newTrigger('checkCameras').timeBased().everyMinutes(5).create();
  ScriptApp.newTrigger('dailySummary').timeBased().inTimezone(TZ).everyDays(1).atHour(8).nearMinute(0).create();
}

function sendMail(subject, body) {
  const to = (props().getProperty('ALERT_EMAILS') || '').split(',').map((a) => a.trim()).filter(String).join(',');
  if (!to) throw new Error('ALERT_EMAILS is empty');
  MailApp.sendEmail({ to: to, subject: subject, body: body, name: 'EthoGrid' });
}

function doPost(e) {
  const answer = (o) => ContentService.createTextOutput(JSON.stringify(o)).setMimeType(ContentService.MimeType.JSON);
  try {
    const data = JSON.parse(e.postData.contents);
    const secret = props().getProperty('WATCH_SECRET');
    if (!secret || data.secret !== secret) return answer({ ok: false, error: 'forbidden' });
    const lock = LockService.getScriptLock();
    lock.waitLock(20000);
    try {
      if (data.type === 'alert') receiveAlert(data);
      else if (data.type === 'heartbeat') receiveHeartbeat(data);
      else if (data.type === 'report') props().setProperty('report', JSON.stringify({ date: data.date, cameras: data.cameras }));
      else if (data.type === 'video') logVideo(data);
      else return answer({ ok: false, error: 'unknown type' });
    } finally {
      lock.releaseLock();
    }
    return answer({ ok: true });
  } catch (err) {
    console.error(err);
    return answer({ ok: false, error: 'failed' });   // the Pi keeps the alert and tries again
  }
}

function logVideo(v) {
  if (!/^[\w-]+$/.test(v.enclosure) || !/^\w+$/.test(v.camera_id) || !/^[\w.-]+$/.test(v.filename)) throw new Error('bad video row');
  const book = SpreadsheetApp.getActiveSpreadsheet();
  let sheet = book.getSheetByName(v.enclosure);
  if (!sheet) {
    sheet = book.insertSheet(v.enclosure);
    sheet.appendRow(VIDEO_HEADERS);
    sheet.setFrozenRows(1);
    sheet.getRange('A:G').setFontFamily('Times New Roman').setHorizontalAlignment('center');
    sheet.getRange('1:1').setFontWeight('bold');
    sheet.getRange('A2:A').setNumberFormat('yyyy-mm-dd hh:mm');
  }
  const last = sheet.getLastRow();
  const from = Math.max(1, last - 2000);
  if (last && sheet.getRange(from, 4, last - from + 1, 1).getValues().some((r) => r[0] === v.filename)) return;  // sent twice
  const link = /^[\w-]+$/.test(v.file_id || '') ? '=HYPERLINK("https://drive.google.com/file/d/' + v.file_id + '/view","Open video")' : '';
  sheet.appendRow([v.timestamp, v.enclosure, v.camera_id, v.filename, link, Number(v.seconds) || '', Number(v.size_mb) || '']);
}

function receiveAlert(a) {
  const cache = CacheService.getScriptCache();
  if (cache.get(a.id)) return;                       // already sent; the Pi missed our answer
  sendMail(a.subject, a.body);
  cache.put(a.id, '1', 21600);
}

function receiveHeartbeat(h) {
  const key = 'cam:' + h.enclosure + ' ' + h.camera_id;
  const cam = JSON.parse(props().getProperty(key) || '{}');
  cam.seen = Date.now();
  cam.lastPicture = h.last_saved_slot ? h.last_saved_slot * 1000 : 0;
  cam.problem = h.problem || '';
  cam.pending = h.pending_uploads || 0;
  cam.videoOn = !!h.video_on;
  cam.lastVideo = h.last_video_slot ? h.last_video_slot * 1000 : 0;
  cam.pendingVideos = h.pending_videos || 0;
  props().setProperty(key, JSON.stringify(cam));
}

function cameras() {
  const all = props().getProperties();
  return Object.keys(all).filter((k) => k.indexOf('cam:') === 0).sort()
    .map((k) => ({ key: k, name: k.slice(4), state: JSON.parse(all[k]) }));
}

/** Every 5 minutes. A flag is saved only after its email has gone, so a failed email is retried. */
function checkCameras() {
  const lock = LockService.getScriptLock();
  lock.waitLock(20000);
  try {
    const now = Date.now();
    const bad = [], back = [];
    cameras().forEach((c) => {
      const s = c.state;
      const silent = now - s.seen > SILENT_MIN * 60000;
      const noPicture = !silent && s.lastPicture && now - s.lastPicture > NO_PICTURE_MIN * 60000;
      if (silent || noPicture) {
        if (!s.warned || now - s.warned > REMIND_HOURS * 3600000) {
          s.warned = now;
          bad.push({ c: c, text: c.name + (silent
            ? ': nothing heard from the Raspberry Pi since ' + when(s.seen)
            : ': the Pi is running, but the last new picture was at ' + when(s.lastPicture)) });
        }
      } else if (s.warned) {
        s.warned = 0;
        back.push({ c: c, text: c.name + ': reporting normally again' });
      }
    });
    const save = (x) => props().setProperty(x.c.key, JSON.stringify(x.c.state));
    if (bad.length) {
      sendMail('[EthoGrid] URGENT: ' + bad.map((x) => x.c.name).join(', ') + ' not reporting',
        bad.map((x) => x.text).join('\n') + '\n\nWhat to check, in order:\n' +
        '1. Is there power at the enclosure, and is the Raspberry Pi\'s light on?\n' +
        '2. Is the internet working there? If only the internet is down, pictures are kept on the Pi and sent later.\n' +
        '3. Unplug the Raspberry Pi, wait 10 seconds, and plug it in again. It starts by itself.');
      bad.forEach(save);
    }
    if (back.length) {
      sendMail('[EthoGrid] ' + back.map((x) => x.c.name).join(', ') + ' reporting again', back.map((x) => x.text).join('\n'));
      back.forEach(save);
    }
  } finally {
    lock.releaseLock();
  }
}

function dailySummary() {
  const now = Date.now();
  const yesterday = Utilities.formatDate(new Date(now - 86400000), TZ, 'yyyy-MM-dd');
  const report = JSON.parse(props().getProperty('report') || '{}');
  const lines = [];
  let allGood = true;
  if (report.date === yesterday) {
    lines.push('Pictures on ' + yesterday + ':');
    report.cameras.forEach((r) => {
      const full = r.valid === r.expected;
      if (!full) allGood = false;
      lines.push('  ' + r.camera + ': ' + r.valid + ' of ' + r.expected + (full ? ' (complete)' : ', ' + (r.expected - r.valid) + ' MISSING'));
      if (r.duplicates) lines.push('    duplicates found: ' + r.duplicates);
      if (!full) {
        lines.push('    when: ' + r.gaps.join('; '));
        lines.push('    why: ' + r.causes.join('; '));
      }
    });
  } else {
    allGood = false;
    lines.push('No nightly report arrived for ' + yesterday + '. The Raspberry Pi may have been off or offline at 00:20.');
  }
  lines.push('', 'Right now:');
  const cams = cameras();
  if (!cams.length) { allGood = false; lines.push('  No camera has reported yet.'); }
  cams.forEach((c) => {
    const s = c.state;
    const silent = now - s.seen > SILENT_MIN * 60000;
    const videoLate = s.videoOn && now - (s.lastVideo || 0) > NO_PICTURE_MIN * 60000;
    if (silent || s.problem || videoLate) allGood = false;
    lines.push('  ' + c.name + ': ' + (silent ? 'NOT REPORTING since ' + when(s.seen) : s.problem || 'working') +
      '. Last picture ' + (s.lastPicture ? when(s.lastPicture) : 'none yet') + '. Waiting to upload: ' + (s.pending || 0) + '.' +
      (s.videoOn ? ' Last video ' + (s.lastVideo ? when(s.lastVideo) : 'none yet') + (videoLate ? ' (LATE)' : '') +
        ', waiting to upload: ' + (s.pendingVideos || 0) + '.' : ''));
  });
  sendMail('[EthoGrid] Daily summary: ' + (allGood ? 'all complete' : 'NEEDS ATTENTION'), lines.join('\n'));
}

/** Run by hand after removing a camera for good, so it stops raising alarms. */
function forgetAllCameras() {
  cameras().forEach((c) => props().deleteProperty(c.key));
}
