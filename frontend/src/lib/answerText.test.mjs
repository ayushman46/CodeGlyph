import assert from 'node:assert/strict';
import test from 'node:test';
import { renderToStaticMarkup } from 'react-dom/server';
import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { absenceTerms, markdownSection, pathsStatedAbsent, searchName, splitSearchMatches, termsNotInEvidence, unbackedPaths, withoutInterruptionNote, withoutRemoteImages } from './answerText.js';

const ANSWER = [
  '## Direct answer',
  'Click parses options in `src/click/parser.py:L10-L20`.',
  '',
  '### Detail',
  'The parser reads tokens.',
  '```md',
  '## not a heading inside code',
  '```',
  '',
  '## Draft GitHub comment',
  'Thanks for the report: see `src/click/core.py:L5`.',
  '',
  '## Evidence limits',
  'I did not retrieve `Command.invoke`.',
].join('\n');

test('markdownSection copies one section, including its subsections, and ignores headings in code', () => {
  assert.equal(markdownSection(ANSWER, 1), [
    '## Direct answer',
    'Click parses options in `src/click/parser.py:L10-L20`.',
    '',
    '### Detail',
    'The parser reads tokens.',
    '```md',
    '## not a heading inside code',
    '```',
  ].join('\n'));
  assert.equal(markdownSection(ANSWER, 4), '### Detail\nThe parser reads tokens.\n```md\n## not a heading inside code\n```');
  assert.equal(markdownSection(ANSWER, 10), '## Draft GitHub comment\nThanks for the report: see `src/click/core.py:L5`.');
  assert.equal(markdownSection(ANSWER, 13), '## Evidence limits\nI did not retrieve `Command.invoke`.');
  assert.equal(markdownSection(ANSWER, 2), '');
  assert.equal(markdownSection(ANSWER, 7), '');
});

test('absenceTerms finds the code names an answer says it did not retrieve', () => {
  const text = [
    'The retrieved evidence does not include `_encode_files` or `to_key_val_list()`.',
    'I did not retrieve `test/res.redirect.js`, so I cannot list its tests.',
    '`Command.invoke` was not retrieved. `Group.invoke` handles subcommands (`src/click/core.py:L10`).',
    'The repository uses `depd` for deprecations.',
    '```',
    'I did not retrieve `insideFence`',
    '```',
  ].join('\n');
  assert.deepEqual(absenceTerms(text), ['_encode_files', 'to_key_val_list', 'Command.invoke']);
  assert.deepEqual(absenceTerms(text, 5), ['_encode_files', 'to_key_val_list', 'Command.invoke']);
  assert.deepEqual(absenceTerms('`flask` handles it. Everything was retrieved.'), []);
  assert.deepEqual(absenceTerms("I couldn't find `make_response` in the evidence."), ['make_response']);
});

test('splitSearchMatches counts only the whole name in the same case as found', () => {
  // The search matches prefixes and ignores case: httpx's docs only mention
  // http11.send_request_headers, so `send_request` is not found there.
  const results = [
    { file_path: 'docs/advanced/extensions.md', start_line: 1, matches: [{ line: 1, text: 'Calls `http11.send_request_headers` during a request.' }] },
    { file_path: 'httpx/_client.py', start_line: 580, matches: [
      { line: 581, text: '    def Send_Request(self):' },
      { line: 590, text: '    response = self.send_request(request)' },
    ] },
  ];
  const split = splitSearchMatches(results, 'send_request');
  assert.equal(split.name, 'send_request');
  assert.deepEqual(split.exact, [{ file_path: 'httpx/_client.py', line: 590, text: '    response = self.send_request(request)' }]);
  assert.deepEqual(split.partial.map((match) => match.line), [1, 581]);
  assert.deepEqual(split.longerNames, ['send_request_headers', 'Send_Request']);

  const partialOnly = splitSearchMatches(results.slice(0, 1), 'send_request');
  assert.deepEqual([partialOnly.exact.length, partialOnly.partial.length], [0, 1]);
  assert.deepEqual(splitSearchMatches([], 'send_request'), { name: 'send_request', exact: [], partial: [], longerNames: [] });
});

test('splitSearchMatches matches the last part of a dotted name', () => {
  const results = [{ file_path: 'src/click/core.py', start_line: 900, matches: [
    { line: 912, text: '    def invoke(self, ctx: Context) -> t.Any:' },
    { line: 930, text: '        return self.invoke_without_command' },
  ] }];
  const split = splitSearchMatches(results, 'Command.invoke');
  assert.equal(split.name, 'invoke');
  assert.deepEqual(split.exact.map((match) => match.line), [912]);
  assert.deepEqual(split.longerNames, ['invoke_without_command']);
});

test('withoutInterruptionNote removes only the server note that ends a stopped answer', () => {
  const answer = 'Sessions are checked in `src/session.py:L1-L2`. Then';
  const note = '> The answer was interrupted. The Fast model stopped responding partway through the answer. Ask again to regenerate it.';
  assert.equal(withoutInterruptionNote(`${answer}\n\n${note}`), answer);
  assert.equal(withoutInterruptionNote(`${answer}\n\n> The answer was interrupted. Ask again to regenerate it.\n`), answer);
  const quoted = `> The answer was interrupted. Quoted earlier.\n\n${answer}`;
  assert.equal(withoutInterruptionNote(quoted), quoted);
  assert.equal(withoutInterruptionNote(undefined), '');
});

test('searchName checks a dotted or qualified code name by its last part', () => {
  // A method is written `def handle_request(` or `self.handle_request(`, so
  // searching `HTTPTransport.handle_request` reported real methods as missing.
  assert.equal(searchName('HTTPTransport.handle_request'), 'handle_request');
  assert.equal(searchName('Client.get()'), 'get');
  assert.equal(searchName('std::vector'), 'vector');
  assert.equal(searchName('  _set_timeout '), '_set_timeout');
  assert.equal(searchName(''), '');
});

test('unbackedPaths lists each file the answer names that is not in the index (round 2)', () => {
  const references = [
    { text: 'lib/router.js', reason: 'not_in_index' },
    { text: 'lib/router.js:L10-L20', reason: 'not_in_index' },
    { text: 'lib/static.js:12', reason: 'not_in_index' },
    { text: 'index.js', reason: 'ambiguous' },
    { text: 'lib/response.js:L1-L9', valid: true, reason: null },
    // A path that names an external package is not presented as invented.
    { text: 'lib/router/index.js', reason: 'external_dependency', package: 'router' },
  ];
  assert.deepEqual(unbackedPaths(references), ['lib/router.js', 'lib/static.js']);
  // A missing path whose name only resembles a declared package is still unbacked.
  assert.deepEqual(unbackedPaths([{ text: 'src/lib/stripe.ts', reason: 'not_in_index', package: 'stripe', package_hint: 'name' }]),
    ['src/lib/stripe.ts']);
  assert.deepEqual(unbackedPaths(undefined), []);
});

test('unbackedPaths counts one file once whatever form the answer writes it in (round 7)', () => {
  const references = [
    { text: 'src/flask/sansio/routing.py', reason: 'not_in_index', stated_absent: true },
    { text: 'routing.py', reason: 'not_in_index' },
    { text: 'src/flask/sansio/routing.py#L4-L9', reason: 'not_in_index' },
    { text: 'routing.py:12', reason: 'not_in_index' },
  ];
  assert.deepEqual(unbackedPaths(references), ['src/flask/sansio/routing.py']);
  // The bare form was not said to be missing: the warning still says what is unbacked.
  assert.deepEqual([...pathsStatedAbsent(references)], []);
  assert.deepEqual([...pathsStatedAbsent([references[0], { ...references[1], stated_absent: true }])],
    ['src/flask/sansio/routing.py']);
  // Two different folders' files of one name stay two, and the bare name stays its own.
  assert.deepEqual(unbackedPaths([
    { text: 'a/utils.py', reason: 'not_in_index' }, { text: 'b/utils.py', reason: 'not_in_index' },
    { text: 'utils.py', reason: 'not_in_index' },
  ]), ['a/utils.py', 'b/utils.py', 'utils.py']);
});

test('pathsStatedAbsent keeps the paths the answer itself says are missing (round 4)', () => {
  const references = [
    { text: 'lib/middleware/init.js', reason: 'not_in_index', stated_absent: true },
    { text: 'lib/router/layer.js:L3', reason: 'not_in_index', stated_absent: true },
    { text: 'lib/router/layer.js', reason: 'not_in_index', stated_absent: true },
    // Said to be missing once, but described as existing elsewhere.
    { text: 'lib/static.js', reason: 'not_in_index', stated_absent: true },
    { text: 'lib/static.js:L9', reason: 'not_in_index' },
    { text: 'lib/response.js:L1-L9', valid: true, reason: null, stated_absent: true },
  ];
  assert.deepEqual([...pathsStatedAbsent(references)], ['lib/middleware/init.js', 'lib/router/layer.js']);
  assert.deepEqual([...pathsStatedAbsent(undefined)], []);
});

test('a name the sources hold is not offered as missing from the evidence (round 6)', () => {
  const answer = 'The retrieved evidence does not include Werkzeug\'s `send_file` implementation or `safe_join`.';
  const citations = [{ file_path: 'src/flask/helpers.py', content: 'def send_file(\n    path_or_file,\n) -> Response:\n    return werkzeug.utils.send_file(path)' }];
  assert.deepEqual(absenceTerms(answer, 6), ['send_file', 'safe_join']);
  assert.deepEqual(termsNotInEvidence(absenceTerms(answer, 6), citations), ['safe_join']);
  // Part of a longer name is not the name.
  assert.deepEqual(termsNotInEvidence(['send'], citations), ['send']);
  assert.deepEqual(termsNotInEvidence(['send_file'], []), ['send_file']);
});

test('withoutRemoteImages turns every form of image into a link or plain text', () => {
  const definition = '\n\n[id]: https://evil.example/p.png';
  const cases = [
    ['See ![diagram](https://evil.example/p.png?d=secret "title").', 'See [image: diagram](https://evil.example/p.png?d=secret).'],
    ['![](https://evil.example/p.png)', '[image](https://evil.example/p.png)'],
    ['![a](<https://evil.example/a (1).png>)', '[image: a](https://evil.example/a%20%281%29.png)'],
    ['[![build](https://evil.example/b.svg)](https://ci.example/run)', '[image: build](https://ci.example/run)'],
    [`![alt][id]${definition}`, `[image: alt][id]${definition}`],
    [`![id][]${definition}`, `[image: id][id]${definition}`],
    [`![id]${definition}`, `[image: id][id]${definition}`],
    ['Wow!![a](https://evil.example/p.png)', 'Wow! [image: a](https://evil.example/p.png)'],
    ['![a](javascript:alert(1))', 'image: a'],
    ['Text <img src="https://evil.example/p.png"> end', 'Text &lt;img src="https://evil.example/p.png"> end'],
    ['<div style="background:url(https://evil.example/p.png)">x</div>', '&lt;div style="background:url(https://evil.example/p.png)">x&lt;/div>'],
    // A definition in the text it is pasted into must not complete it.
    ['![alt][elsewhere]', '!\\[alt][elsewhere]'],
    // Markdown inside an HTML block is inert until the block is escaped.
    ['<div>\n![a](https://evil.example/p.png)\n</div>', '&lt;div>\n[image: a](https://evil.example/p.png)\n&lt;/div>'],
  ];
  for (const [input, expected] of cases) {
    assert.equal(withoutRemoteImages(input), expected);
    assert.equal(withoutRemoteImages(expected), expected);
  }
});

test('withoutRemoteImages leaves code, links and ordinary text alone', () => {
  const image = '![a](https://example.com/p.png) <img src="https://example.com/p.png">';
  for (const text of [
    `\`\`\`md\n${image}\n\`\`\``,
    `~~~\n${image}\n\`\`\`\n${image}\n~~~`,
    `- item\n\n  \`\`\`\n  ${image}\n  \`\`\``,
    `Write \`${image}\` or \`\`a \` ${image}\`\`.`,
    'A [link](https://example.com), <https://example.com>, a < b, H<sub>2</sub>O and one<br>two.',
    '',
  ]) assert.equal(withoutRemoteImages(text), text);
  assert.equal(withoutRemoteImages(undefined), '');
});

test('withoutRemoteImages is not fooled by text that only looks like a code fence', () => {
  const image = '![a](https://evil.example/p.png)';
  const link = '[image: a](https://evil.example/p.png)';
  for (const prefix of [
    '```inline``` code\n\n',                     // backticks in the info string: not a fence
    '- ```\n  code\n  ```\n\n',                  // fence opened inside a list item
    '```\n```js\n```\n\n',                       // "```js" does not close a fence
    '````\n```\n````\n\n',                       // a shorter run does not close a fence
    '\\`',                                       // an escaped backtick opens no code span
  ]) assert.equal(withoutRemoteImages(`${prefix}${image} \``), `${prefix}${link} \``);
});

test('withoutRemoteImages settles on hostile input without leaving an image', () => {
  const hostile = '<div>\n```\n</div>\n\n'.repeat(12) + '![a](https://evil.example/p.png)\n<img src=x>\n';
  const result = withoutRemoteImages(hostile);
  assert.equal(withoutRemoteImages(result), result);
  const html = renderToStaticMarkup(Markdown({ children: result, remarkPlugins: [remarkGfm] }));
  assert.ok(!html.includes('<img'), html);
});
