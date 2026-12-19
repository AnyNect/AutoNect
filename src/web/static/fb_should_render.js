/* Pure helper: should a feedback response be rendered as an assistant turn?
 *
 * WHY THIS EXISTS (2026-12-19 attach bug):
 *   Every feedback handler guarded addMessage behind `if (fbData.answer)`.
 *   When the AI replied with ONLY a skill fence (attach, ...) and no
 *   surrounding prose, _extract_response stripped the fence from the
 *   answer, leaving answer === '' while commands still carried the parsed
 *   skill entry.  The empty answer skipped addMessage -> the skill card
 *   never rendered -> createSkillSection never fired sendAttachFeedback ->
 *   the files never reached the AI.  A refresh showed the card because
 *   the server had already stored the message with its commands[].
 *
 *   Rule: render when there is an answer OR any command/skill to show.
 *   Loaded by the browser (index.html) and by node tests.
 */
(function (root) {
    function shouldRenderFeedback(fbData) {
        if (!fbData) return false;
        if (fbData.answer) return true;
        return !!(fbData.commands && fbData.commands.length > 0);
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = { shouldRenderFeedback: shouldRenderFeedback };
    } else {
        root.shouldRenderFeedback = shouldRenderFeedback;
    }
})(typeof window !== 'undefined' ? window : globalThis);
