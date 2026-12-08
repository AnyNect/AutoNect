/* Restart-report gating, extracted so it is unit-testable.
 *
 * The bug this guards (2026-12-08): forwardRestartReport fired an
 * out-of-band AI turn and its finally{} cleared isProcessing and
 * called processNextQueueTask() with no check for pending command
 * work -- the queue-bypass class (issue #7 through a new door). It
 * also had no dedupe, so an identical report redelivered on every
 * /ws/events reconnect (server --reload reloads the status file).
 *
 * decideRestartReport() returns one of:
 *   {action:'run'}       safe to start the turn now
 *   {action:'defer'}     command work pending; hold the report
 *   {action:'duplicate'} identical report already handled
 */
function restartReportSig(content) {
    return content.length + ':' + content.slice(0, 120);
}

function decideRestartReport(content, state) {
    // state: { lastSig, hasPendingCommandWork }
    if (state.lastSig === restartReportSig(content)) {
        return { action: 'duplicate', sig: state.lastSig };
    }
    const sig = restartReportSig(content);
    if (state.hasPendingCommandWork) {
        return { action: 'defer', sig: sig };
    }
    return { action: 'run', sig: sig };
}

if (typeof module !== 'undefined' && module.exports) {
    module.exports = { decideRestartReport, restartReportSig };
}
