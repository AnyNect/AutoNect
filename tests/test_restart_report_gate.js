/* Regression tests for the 2026-12-08 restart-report queue bypass. */
const assert = require('assert');
const { decideRestartReport, restartReportSig } = require('../src/web/static/restart_report.js');

let pass = 0, fail = 0;
function t(name, fn) {
    try { fn(); console.log('  ok   ' + name); pass++; }
    catch (e) { console.log('  FAIL ' + name + ' -> ' + e.message); fail++; }
}

t('runs when idle', () => {
    const r = decideRestartReport('REPORT A', { lastSig: null, hasPendingCommandWork: false });
    assert.strictEqual(r.action, 'run');
});

t('defers when command work pending', () => {
    const r = decideRestartReport('REPORT A', { lastSig: null, hasPendingCommandWork: true });
    assert.strictEqual(r.action, 'defer');
    assert.strictEqual(r.sig, restartReportSig('REPORT A'));
});

t('identical redelivery is a duplicate', () => {
    const sig = restartReportSig('REPORT A');
    const r = decideRestartReport('REPORT A', { lastSig: sig, hasPendingCommandWork: false });
    assert.strictEqual(r.action, 'duplicate');
});

t('duplicate beats defer (no re-defer loop)', () => {
    const sig = restartReportSig('REPORT A');
    const r = decideRestartReport('REPORT A', { lastSig: sig, hasPendingCommandWork: true });
    assert.strictEqual(r.action, 'duplicate');
});

t('a different report still runs', () => {
    const sig = restartReportSig('REPORT A');
    const r = decideRestartReport('REPORT B', { lastSig: sig, hasPendingCommandWork: false });
    assert.strictEqual(r.action, 'run');
});

console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
