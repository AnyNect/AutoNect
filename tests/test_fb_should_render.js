/* Regression tests for the 2026-12-19 attach bug.
 *
 * The bug: every feedback handler guarded addMessage behind
 * `if (fbData.answer)`.  An attach-only reply (skill fence, no prose)
 * has answer === '' and commands.length > 0 -> addMessage was skipped
 * -> the skill card never rendered and sendAttachFeedback never ran.
 *
 * Rule: render when there is an answer OR any command/skill to show.
 */
const assert = require('assert');
const { shouldRenderFeedback } = require('../src/web/static/fb_should_render.js');

let pass = 0, fail = 0;
function t(name, fn) {
    try { fn(); console.log('  ok   ' + name); pass++; }
    catch (e) { console.log('  FAIL ' + name + ' -> ' + e.message); fail++; }
}

console.log('fb_should_render:');

t('normal answer renders', function () {
    assert.strictEqual(shouldRenderFeedback({ answer: 'hello', commands: [] }), true);
});

t('attach-only reply (empty answer + commands) renders', function () {
    assert.strictEqual(shouldRenderFeedback({
        answer: '', thinking: 'x',
        commands: [{ skill: 'attach', code: '/tmp/a.png' }]
    }), true);
});

t('command-only reply renders', function () {
    assert.strictEqual(shouldRenderFeedback({
        answer: '', commands: [{ skill: 'command', code: 'ls' }]
    }), true);
});

t('no answer and no commands does not render', function () {
    assert.strictEqual(shouldRenderFeedback({ answer: '', commands: [] }), false);
});

t('null/undefined does not throw', function () {
    assert.strictEqual(shouldRenderFeedback(null), false);
    assert.strictEqual(shouldRenderFeedback(undefined), false);
});

t('missing commands field with empty answer does not render', function () {
    assert.strictEqual(shouldRenderFeedback({ answer: '' }), false);
});

console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
