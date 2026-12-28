// Runs watcher/Code.gs against stand-ins for the Google services.
const fs = require('fs'), path = require('path'), vm = require('vm'), assert = require('assert');
let now = Date.UTC(2026, 11, 26, 3, 0), props = {}, cache = {}, mail = [], mailDown = false, triggers = [], tabs = {};
const tab = () => { const rows = [], any = new Proxy({}, { get: () => () => any }); return { rows, appendRow: (r) => rows.push(r), setFrozenRows() {}, getLastRow: () => rows.length,
  getRange: (r, c, n) => (typeof r === 'string' ? any : { getValues: () => rows.slice(r - 1, r - 1 + n).map((x) => [x[c - 1]]) }) }; };
class FakeDate extends Date { constructor(...a) { super(...(a.length ? a : [now])); } static now() { return now; } }
const chain = (o) => new Proxy({}, { get: (_, k) => (...a) => { if (k === 'create') triggers.push(o); return chain(o); } });
const ctx = vm.createContext({
  Date: FakeDate, JSON, Object, Error, console: { error() {} },
  PropertiesService: { getScriptProperties: () => ({ getProperty: (k) => props[k] ?? null, setProperty: (k, v) => { props[k] = v; },
    getProperties: () => ({ ...props }), deleteProperty: (k) => { delete props[k]; } }) },
  CacheService: { getScriptCache: () => ({ get: (k) => cache[k] ?? null, put: (k, v) => { cache[k] = v; } }) },
  LockService: { getScriptLock: () => ({ waitLock() {}, releaseLock() {} }) },
  SpreadsheetApp: { getActiveSpreadsheet: () => ({ getSheetByName: (n) => tabs[n] ?? null, insertSheet: (n) => (tabs[n] = tab()) }) },
  MailApp: { sendEmail: (m) => { if (mailDown) throw new Error('quota'); mail.push(m); } },
  ScriptApp: { getProjectTriggers: () => [], deleteTrigger() {}, newTrigger: (n) => ({ timeBased: () => chain(n) }) },
  Utilities: { formatDate: (d, tz, f) => { const s = new Date(d.getTime() + 19800000).toISOString(); return f === 'yyyy-MM-dd' ? s.slice(0, 10) : s.slice(0, 16); } },
  ContentService: { MimeType: { JSON: 1 }, createTextOutput: (t) => ({ setMimeType: () => t }) },
});
vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'watcher', 'Code.gs'), 'utf8'), ctx);
const post = (o) => JSON.parse(ctx.doPost({ postData: { contents: JSON.stringify(o) } }));
const beat = (cam, extra) => post({ secret: 's', type: 'heartbeat', enclosure: 'D-4', camera_id: cam, last_saved_slot: now / 1000 - 60, ...extra });
const minutes = (n, beating = []) => { for (let i = 0; i < n; i += 5) { now += 300000; beating.forEach((c) => beat(c)); ctx.checkCameras(); } };

assert.throws(() => ctx.setup());                                   // refuses to run unprotected
assert.equal(post({ type: 'alert', id: 'x' }).ok, false);           // no secret configured: nothing accepted
Object.assign(props, { WATCH_SECRET: 's', ALERT_EMAILS: 'a@example.org, b@example.org' });
ctx.setup();
assert.deepEqual(triggers, ['checkCameras', 'dailySummary']);
assert.equal(mail.pop().to, 'a@example.org,b@example.org');
assert.equal(post({ secret: 'wrong', type: 'alert', id: 'x' }).ok, false);

const alert = { secret: 's', type: 'alert', id: '1', subject: 'S', body: 'B' };
mailDown = true; assert.equal(post(alert).ok, false);               // the Pi must keep it and retry
mailDown = false; assert.equal(post(alert).ok, true); assert.equal(post(alert).ok, true);
assert.equal(mail.length, 1); mail = [];                            // one email, though sent twice

beat('cam1'); beat('cam2');
minutes(60, ['cam1', 'cam2']); assert.equal(mail.length, 0);        // healthy: quiet
minutes(15, ['cam1']); assert.equal(mail.length, 0);
minutes(5, ['cam1']); assert.equal(mail.length, 1); assert.match(mail[0].subject, /URGENT: D-4 cam2 not/);
minutes(5 * 60, ['cam1']); assert.equal(mail.length, 1);            // no flood
minutes(70, ['cam1']); assert.equal(mail.length, 2);                // reminder after six hours
minutes(5, ['cam1', 'cam2']); assert.match(mail[2].subject, /cam2 reporting again/); mail = [];

mailDown = true;                                                    // Pi loses power while email is failing
assert.throws(() => minutes(20)); now += 300000;
mailDown = false; ctx.checkCameras();
assert.equal(mail.length, 1); assert.match(mail[0].subject, /cam1, D-4 cam2/); mail = [];
minutes(5, ['cam1', 'cam2']); mail = [];

for (let i = 0; i < 12; i++) { now += 300000; beat('cam1'); beat('cam2', { last_saved_slot: now / 1000 - 3600 }); ctx.checkCameras(); }
assert.equal(mail.length, 1); assert.match(mail[0].body, /last new picture/); mail = [];

ctx.dailySummary(); assert.match(mail[0].body, /No nightly report/); mail = [];
const y = new Date(now + 19800000 - 86400000).toISOString().slice(0, 10);
post({ secret: 's', type: 'report', date: y, cameras: [{ camera: 'D-4 cam1', valid: 288, expected: 288, gaps: [], causes: [] },
  { camera: 'D-4 cam2', valid: 286, expected: 288, duplicates: 2, gaps: ['01:00 to 01:05'], causes: ['frozen (2)'] }] });
ctx.dailySummary();
assert.match(mail[0].subject, /NEEDS ATTENTION/); assert.match(mail[0].body, /cam2: 286 of 288, 2 MISSING/);
assert.match(mail[0].body, /01:00 to 01:05/);

const video = { secret: 's', type: 'video', enclosure: 'D-4', camera_id: 'cam1', timestamp: '2026-12-28 17:35', filename: 'D-4-cam1-17-35-2026-12-28.mp4', file_id: 'abc_1', seconds: 30, size_mb: 8.1 };
assert.equal(post({ ...video, secret: 'wrong' }).ok, false); assert.deepEqual(tabs, {});
assert.equal(post(video).ok, true); assert.equal(post(video).ok, true);       // sent twice, one row
assert.equal(post({ ...video, filename: '=IMPORTXML("x")' }).ok, false);
assert.equal(tabs['D-4'].rows.length, 2);
assert.deepEqual([...tabs['D-4'].rows[0]], ['Timestamp', 'Enclosure', 'Camera', 'Filename', 'Link', 'Length (s)', 'Size (MB)']);
assert.match(tabs['D-4'].rows[1][4], /file\/d\/abc_1\/view/);
console.log('watcher ok');
