import { expect, test } from '@playwright/test';
import { CITED_PATH, SHA, mockApi } from './fixtures.js';

// Answer trust: cut-off answers with Continue, code names and references the
// index does not back, named model failures, and copying with permalinks.

test.use({ baseURL: process.env.E2E_WORKSPACE_URL || 'http://127.0.0.1:4174' });

const GITHUB_URL = 'https://github.com/calcom/cal.com.git';
const snapshot = { commit_sha: SHA, github_url: GITHUB_URL };
const sse = (events) => `: connected\n\n${events.map(([event, data]) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`).join('')}`;
const verified = { text: `${CITED_PATH}:L42-L118`, file_path: CITED_PATH, start_line: 42, end_line: 118, valid: true };
const done = (fields) => ({
  mode: 'rag', citations: [], tool_calls: [], latency_ms: 900, model_profile: 'fast', workflow: 'general', evidence_plan: {},
  edit_suggestion: null, edit_ticket: null, snapshot, answer_references: [verified], unverified_identifiers: [],
  answer_failure: null, answer_notice: null, message_id: 'stored-1', truncated: false, ...fields,
});

/** Answers every POST /query/stream with `handler(payload)` (an SSE event list) and records the payloads. */
const routeStream = async (page, handler) => {
  const payloads = [];
  await page.route('**/api/query/stream', (route) => {
    const payload = route.request().postDataJSON();
    payloads.push(payload);
    return route.fulfill({ status: 200, headers: { 'content-type': 'text/event-stream' }, body: sse(handler(payload)) });
  });
  return payloads;
};

const ask = async (page, question = 'How does booking confirmation work?') => {
  const composer = page.getByRole('textbox', { name: 'Ask about this codebase' });
  await composer.fill(question);
  await composer.press('Enter');
};

const CUT = `## Direct answer\nConfirmation starts in \`${CITED_PATH}:L42-L118\`. The handler then emails the attendee; otherwise it`;
const BASE = `## Direct answer\nConfirmation starts in \`${CITED_PATH}:L42-L118\`. `;

test('a cut-off answer says so, Continue appends the rest, and the flag survives a reload', async ({ page }) => {
  await mockApi(page);
  const payloads = await routeStream(page, (payload) => (payload.continue_from ? [
    ['stage', { stage: 'generating', detail: 'Writing the rest of the answer' }],
    ['continue', { base: BASE, message_id: 'stored-1' }],
    ['token', { text: 'The handler then emails the attendee and marks the booking accepted.' }],
    ['done', done({ answer: `${BASE}The handler then emails the attendee and marks the booking accepted.`, continued: true })],
  ] : [
    ['token', { text: CUT }],
    ['done', done({ answer: CUT, mode: 'truncated', truncated: true })],
  ]));
  await page.goto('/app/r/cal.com');
  await ask(page);

  const notice = page.getByText('This answer reached the length limit');
  await expect(notice).toBeVisible();
  const check = page.locator('[data-slot="answer-check"]').last();
  await expect(check).toContainText('So far, 1 file/line reference exists in the indexed code');
  await expect(page.getByText(/were checked against the indexed code/)).toHaveCount(0);
  await expect(page.getByText('Follow-ups')).toHaveCount(0);

  await page.getByRole('button', { name: 'Continue' }).click();
  await expect(page.getByText('marks the booking accepted.')).toBeVisible();
  await expect(notice).toHaveCount(0);
  await expect(page.getByText('otherwise it')).toHaveCount(0);
  await expect(check).toContainText('1 file/line reference exists in the indexed code');
  await expect(check).not.toContainText('So far');
  expect(payloads[1]).toMatchObject({ continue_from: 'stored-1', repo_name: 'cal.com', model_profile: 'fast' });

  // Stored as truncated: a reload shows the notice again (until continued).
  await page.route('**/api/conversations/**', (route) => route.fulfill({
    status: 200, contentType: 'application/json',
    body: JSON.stringify({
      has_more: false, next_before: null,
      messages: [
        { id: 'q-1', role: 'user', content: 'How does booking confirmation work?', citations: [], tool_calls: [], created_at: '2026-11-01T00:00:00Z' },
        { id: 'stored-1', role: 'assistant', content: CUT, mode: 'truncated', citations: [], tool_calls: [], answer_references: [verified], created_at: '2026-11-01T00:00:01Z' },
      ],
    }),
  }));
  await page.reload();
  await expect(page.getByText('This answer reached the length limit')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Continue' })).toBeEnabled();
});

test('a failed continuation keeps the answer and says why', async ({ page }) => {
  await mockApi(page);
  await routeStream(page, (payload) => (payload.continue_from ? [
    ['continue', { base: BASE, message_id: 'stored-1' }],
    ['error', { detail: 'The rest of the answer could not be written. The Fast model did not respond in time. The answer so far is unchanged.', status: 503 }],
  ] : [['done', done({ answer: CUT, mode: 'truncated', truncated: true })]]));
  await page.goto('/app/r/cal.com');
  await ask(page);
  await page.getByRole('button', { name: 'Continue' }).click();
  await expect(page.getByRole('alert').filter({ hasText: 'The Fast model did not respond in time.' })).toBeVisible();
  await expect(page.getByText('otherwise it')).toBeVisible();
  await expect(page.getByText('This answer reached the length limit')).toBeVisible();
});

test('code names and references the index does not back are flagged with the actual reason', async ({ page }) => {
  await mockApi(page);
  const answer = [
    '## Direct answer',
    `\`_set_timeout\` runs in \`${CITED_PATH}:L42-L118\` inside \`BaseClient.send_request\`.`,
    'Config lives in `package.json:L92-L98`; views in `view.js`; and `lib/gone.js:L3`.',
  ].join('\n');
  await routeStream(page, () => [['done', done({
    answer,
    unverified_identifiers: [{ text: 'BaseClient.send_request', names: ['send_request'] }],
    answer_references: [
      verified,
      { text: 'package.json:L92-L98', file_path: 'package.json', start_line: 92, end_line: 98, valid: false, reason: 'range_outside_evidence' },
      { text: 'view.js', file_path: null, start_line: null, end_line: null, valid: false, reason: 'ambiguous', candidates: ['lib/view.js', 'test/view.js'] },
      { text: 'lib/gone.js:L3', file_path: null, start_line: 3, end_line: 3, valid: false, reason: 'not_in_index' },
    ],
  })]]);
  // The search matches prefixes, as the real one does: only a longer name comes back.
  await page.route('**/api/repos/cal.com/search**', (route) => route.fulfill({
    status: 200, contentType: 'application/json', body: JSON.stringify({ query: 'send_request', results: [
      { file_path: 'docs/advanced/extensions.md', start_line: 1, end_line: 2, matches: [{ line: 1, text: 'Calls `http11.send_request_headers` during a request.' }] },
    ] }),
  }));
  await page.goto('/app/r/cal.com');
  await ask(page, 'List every call site of _set_timeout and show its definition.');

  const prose = page.locator('.prose-answer').last();
  await expect(prose.locator('code[data-identifier-status="not-found"]', { hasText: 'BaseClient.send_request' })).toBeVisible();
  await expect(prose.locator('code[data-identifier-status="not-found"]')).toHaveCount(1);
  const check = page.locator('[data-slot="answer-check"]').last();
  await expect(check).toContainText('2 of 4 file/line references exist in the indexed code');
  await expect(check).toContainText('3 references and 1 code name need a second look');
  await expect(check.locator('li', { hasText: 'BaseClient.send_request' })).toContainText('not found in the indexed code');
  await expect(check.locator('li', { hasText: 'package.json:L92-L98' })).toContainText('exists in the index but was not part of this answer’s evidence');
  await expect(check.locator('li', { hasText: 'view.js' })).toContainText('matches several files');
  await expect(check.getByRole('button', { name: 'test/view.js' })).toBeVisible();
  await expect(check.locator('li', { hasText: 'lib/gone.js:L3' })).toContainText('not in the indexed snapshot');
  await expect(check.locator('li', { hasText: 'package.json:L92-L98' })).not.toContainText('not in the indexed snapshot');
  // A file that is not in the index is called out before the answer, not only in the footer (round 2).
  const warning = page.getByText('This answer names a file that is not in the indexed code');
  await expect(warning).toBeVisible();
  await expect(warning.locator('..')).toContainText('lib/gone.js');
  await expect(warning.locator('..')).not.toContainText('view.js');

  // The out-of-evidence reference is still a link to the indexed file.
  await prose.getByRole('button', { name: /package\.json:92–98 \(exists in the index but was not part of this answer’s evidence\)/ }).click();
  await expect(page.getByRole('complementary', { name: 'File package.json' }).first()).toBeVisible();

  await check.getByRole('button', { name: 'Search code for send_request' }).click();
  const search = page.locator('[data-slot="code-search-check"]');
  await expect(search).toContainText('No exact match for send_request. The search found only other names that contain it, such as send_request_headers:');
  await expect(search).not.toContainText('Found send_request');
  await expect(search.getByRole('list', { name: 'Partial matches' }).getByRole('button', { name: /extensions\.md:1/ })).toBeVisible();
});

test('a name listed as an import a file lacks is marked in that sentence only (review 4)', async ({ page }) => {
  await mockApi(page);
  const claim = 'The only imports of `httpx/_transports/default.py` are `contextlib` and `traceback`.';
  const answer = ['## Direct answer', 'Errors keep their `traceback` for the caller.', '', claim].join('\n');
  await routeStream(page, () => [['done', done({
    answer,
    unverified_identifiers: [{ text: 'traceback', names: ['traceback'], not_imported_by: 'httpx/_transports/default.py', sentence: claim }],
  })]]);
  await page.goto('/app/r/cal.com');
  await ask(page, 'What does httpx/_transports/default.py import?');

  const prose = page.locator('.prose-answer').last();
  await expect(prose.locator('code', { hasText: 'traceback' })).toHaveCount(2);
  const marked = prose.locator('code[data-identifier-status="not-imported"]');
  await expect(marked).toHaveCount(1);
  await expect(marked.locator('xpath=..')).toContainText('The only imports of');
});

test('an answer that says it did not retrieve a name offers a one-click code search', async ({ page }) => {
  await mockApi(page);
  await routeStream(page, () => [['done', done({
    answer: `## Evidence limits\nI did not retrieve \`handleConfirmation\`, so its callers are not listed (\`${CITED_PATH}:L42-L118\`).`,
  })]]);
  await page.goto('/app/r/cal.com');
  await ask(page, 'Who calls handleConfirmation?');
  await page.getByRole('button', { name: 'Search code for handleConfirmation' }).click();
  const result = page.locator('[data-slot="code-search-check"]');
  await expect(result).toContainText('Found handleConfirmation in 1 place in the indexed code');
  await result.getByRole('button', { name: /handleConfirmation\.ts:42/ }).click();
  await expect(page.getByRole('complementary', { name: `File ${CITED_PATH}` }).first()).toBeVisible();
});

test('a dotted method name is searched by its own name, so a real method is found (R2-04)', async ({ page }) => {
  await mockApi(page);
  await routeStream(page, () => [['done', done({
    answer: `## Evidence limits\nI did not retrieve \`HTTPTransport.handle_request\`, so the transport step is not shown (\`${CITED_PATH}:L42-L118\`).`,
  })]]);
  const asked = [];
  await page.route('**/api/repos/cal.com/search**', (route) => {
    asked.push(new URL(route.request().url()).searchParams.get('q'));
    return route.fulfill({
      status: 200, contentType: 'application/json', body: JSON.stringify({ query: 'handle_request', results: [
        { file_path: 'httpx/_transports/default.py', start_line: 220, end_line: 260, matches: [{ line: 230, text: '    def handle_request(self, request):' }] },
      ] }),
    });
  });
  await page.goto('/app/r/cal.com');
  await ask(page, 'Trace Client.get to the transport.');
  await page.getByRole('button', { name: 'Search code for HTTPTransport.handle_request' }).click();
  const result = page.locator('[data-slot="code-search-check"]');
  await expect(result).toContainText('Found handle_request (the last part of HTTPTransport.handle_request) in 1 place in the indexed code');
  expect(asked).toEqual(['handle_request']);
});

test('a bare file name the server resolved opens that file, not a same-named source (round 3)', async ({ page }) => {
  await mockApi(page);
  const opened = [];
  page.on('request', (request) => { if (request.url().includes('/repos/cal.com/file?')) opened.push(new URL(request.url()).searchParams.get('path')); });
  await routeStream(page, () => [['done', done({
    answer: 'The entry file is `index.js`, which loads `lib/express.js`.',
    citations: [{
      file_path: 'examples/mvc/index.js', start_line: 1, end_line: 95, language: 'js', cited_in_answer: false,
      github_url: `https://github.com/calcom/cal.com/blob/${SHA}/examples/mvc/index.js#L1-L95`,
    }],
    answer_references: [
      { text: 'index.js', file_path: 'index.js', start_line: null, end_line: null, valid: true, reason: null },
      { text: 'lib/express.js', file_path: 'lib/express.js', start_line: null, end_line: null, valid: true, reason: null },
    ],
  })]]);
  await page.goto('/app/r/cal.com');
  await ask(page, 'What does index.js load?');
  await page.locator('.prose-answer').last().getByRole('button', { name: /^index\.js/ }).click();
  await expect(page.getByRole('complementary', { name: 'File index.js' }).first()).toBeVisible();
  expect(opened).toContain('index.js');
  expect(opened).not.toContain('examples/mvc/index.js');
});

test('a suggested question uses the workflow and model chosen in the composer (R2-09)', async ({ page }) => {
  await page.addInitScript(() => window.localStorage.setItem('ci-composer', JSON.stringify({ mode: 'ask', workflow: 'onboarding', model: 'detailed' })));
  await mockApi(page);
  const payloads = await routeStream(page, () => [['done', done({ answer: `Routes are defined in \`${CITED_PATH}:L42-L118\`.` })]]);
  await page.goto('/app/r/cal.com');
  await page.getByRole('button', { name: /Where are the API routes defined/ }).first().click();
  await expect.poll(() => payloads.length).toBe(1);
  expect(payloads[0]).toMatchObject({ workflow: 'onboarding', model_profile: 'detailed' });
});

test('picking a workflow closes its menu, so the next click asks the suggestion (round 3)', async ({ page }) => {
  await mockApi(page);
  const payloads = await routeStream(page, () => [['done', done({ answer: `Routes are defined in \`${CITED_PATH}:L42-L118\`.` })]]);
  await page.goto('/app/r/cal.com');
  await page.getByRole('button', { name: /^Workflow:/ }).click();
  await page.getByRole('menuitemradio', { name: /New engineer onboarding/ }).click();
  await expect(page.getByRole('menuitemradio', { name: /New engineer onboarding/ })).toHaveCount(0);
  await page.getByRole('button', { name: /Where are the API routes defined/ }).first().click();
  await expect.poll(() => payloads.length).toBe(1);
  expect(payloads[0]).toMatchObject({ workflow: 'onboarding' });
});

test('a failed Detailed answer names the failure and offers Retry with Fast', async ({ page }) => {
  await mockApi(page);
  const payloads = await routeStream(page, (payload) => (payload.model_profile === 'detailed' ? [['done', done({
    answer: '## Retrieved code context\nNo answer was written. The Detailed model did not respond in time.',
    mode: 'retrieval_fallback', model_profile: 'detailed', answer_references: [],
    answer_failure: { reason: 'timeout', message: 'The Detailed model did not respond in time.', model_profile: 'detailed' },
  })]] : [['done', done({ answer: `Answered quickly from \`${CITED_PATH}:L42-L118\`.` })]]));
  await page.goto('/app/r/cal.com');
  await page.getByRole('button', { name: /Answer model/ }).click();
  await page.getByRole('menuitemradio', { name: /Detailed/ }).click();
  await ask(page, 'I need a go/no-go risk summary for changing confirmation emails.');
  await expect(page.getByText('The Detailed model did not respond in time.').first()).toBeVisible();
  await page.getByRole('button', { name: 'Retry with Fast' }).click();
  await expect(page.getByText('Answered quickly from')).toBeVisible();
  expect(payloads.map((payload) => payload.model_profile)).toEqual(['detailed', 'fast']);
});

test('an answer that stops partway names why and offers Retry with Fast', async ({ page }) => {
  await mockApi(page);
  const failure = {
    reason: 'interrupted', cause: 'timeout', model_profile: 'detailed',
    message: 'The Detailed model stopped responding partway through the answer.',
  };
  const text = `## Direct answer\nConfirmation starts in \`${CITED_PATH}:L42-L118\`. Then the handler`;
  const payloads = await routeStream(page, (payload) => (payload.model_profile === 'detailed' ? [
    ['token', { text }],
    ['done', done({
      answer: `${text}\n\n> The answer was interrupted. ${failure.message} Ask again to regenerate it.`,
      mode: 'partial', model_profile: 'detailed', answer_failure: failure,
    })],
  ] : [['done', done({ answer: `Answered quickly from \`${CITED_PATH}:L42-L118\`.` })]]));
  await page.goto('/app/r/cal.com');
  await page.getByRole('button', { name: /Answer model/ }).click();
  await page.getByRole('menuitemradio', { name: /Detailed/ }).click();
  await ask(page, 'I need a go/no-go risk summary for changing confirmation emails.');

  await expect(page.getByText(failure.message)).toBeVisible();
  await expect(page.getByText('The answer stops there, so the rest is missing.')).toBeVisible();
  // Named once, in the notice: the server's note is not repeated in the reply.
  await expect(page.locator('.prose-answer').last()).not.toContainText('The answer was interrupted');
  await expect(page.locator('[data-slot="answer-check"]').last()).toContainText('So far, 1 file/line reference exists');
  await expect(page.getByRole('button', { name: 'Try again' })).toBeVisible();
  await page.getByRole('button', { name: 'Retry with Fast' }).click();
  await expect(page.getByText('Answered quickly from')).toBeVisible();
  expect(payloads.map((payload) => payload.model_profile)).toEqual(['detailed', 'fast']);
});

test('Copy reply and Copy section put commit-pinned GitHub links on the clipboard', async ({ page, context }) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  await mockApi(page);
  const answer = [
    '## Direct answer',
    `Confirmation is handled in \`${CITED_PATH}:L42-L118\`.`,
    '',
    '## Draft GitHub comment',
    `Thanks for the report. The handler at ${CITED_PATH}:L50-L60 sends the email.`,
  ].join('\n');
  await routeStream(page, () => [['done', done({
    answer,
    answer_references: [verified, { text: `${CITED_PATH}:L50-L60`, file_path: CITED_PATH, start_line: 50, end_line: 60, valid: true }],
  })]]);
  await page.goto('/app/r/cal.com');
  await ask(page);
  const link = (start, end) => `https://github.com/calcom/cal.com/blob/${SHA}/${CITED_PATH}#L${start}-L${end}`;

  await page.getByRole('button', { name: 'Copy reply' }).click();
  const reply = await page.evaluate(() => navigator.clipboard.readText());
  expect(reply).toContain(`[\`${CITED_PATH}:L42-L118\`](${link(42, 118)})`);
  expect(reply).toContain(`[\`${CITED_PATH}:L50-L60\`](${link(50, 60)})`);

  await page.getByRole('heading', { name: 'Draft GitHub comment' }).hover();
  await page.getByRole('button', { name: 'Copy section: Draft GitHub comment' }).click();
  const section = await page.evaluate(() => navigator.clipboard.readText());
  expect(section).toBe(`## Draft GitHub comment\nThanks for the report. The handler at [\`${CITED_PATH}:L50-L60\`](${link(50, 60)}) sends the email.`);
});

test('an imported definition is labelled with what loaded it, and a package path opens its manifest line (provenance)', async ({ page }) => {
  await mockApi(page);
  const opened = [];
  page.on('request', (request) => { if (request.url().includes('/repos/cal.com/file?')) opened.push(new URL(request.url()).searchParams.get('path')); });
  const source = (file_path, start_line, end_line, method, reason) => ({
    file_path, start_line, end_line, language: 'javascript', content: '', symbols: [], cited_in_answer: true,
    retrieval_methods: [method], retrieval_reasons: [reason],
    github_url: `https://github.com/calcom/cal.com/blob/${SHA}/${file_path}#L${start_line}-L${end_line}`,
  });
  const answer = [
    '## Direct answer',
    'The root `index.js:L11` loads `lib/express.js:L36-L56`, the default export `createApplication`.',
    'Routing is not in `lib/router/index.js`: it comes from the external `router` package (`package.json:L57`),',
    'installed at `node_modules/router/index.js`.',
  ].join('\n');
  await routeStream(page, () => [['done', done({
    answer,
    citations: [
      source('index.js', 1, 11, 'requested_file', 'Explicit file path requested in the question'),
      source('lib/express.js', 36, 56, 'imported_definition',
        'Imported definition: default export `createApplication`, loaded by index.js:11 (`./lib/express`); exported at lib/express.js:27'),
      source('package.json', 57, 57, 'external_package',
        'External package declared in the manifest: router ^2.2.0 (package.json:57); imported by lib/application.js:26'),
    ],
    answer_references: [
      { text: 'index.js:L11', file_path: 'index.js', start_line: 11, end_line: 11, valid: true },
      { text: 'lib/express.js:L36-L56', file_path: 'lib/express.js', start_line: 36, end_line: 56, valid: true },
      // Named like the package but not in the index: may be invented, so
      // it stays flagged and carries the package only as a hint.
      {
        text: 'lib/router/index.js', file_path: null, start_line: null, end_line: null, valid: false, reason: 'not_in_index',
        package_hint: 'name', package: 'router', version: '^2.2.0', ecosystem: 'npm', manifest_path: 'package.json', manifest_line: 57,
      },
      {
        text: 'node_modules/router/index.js', file_path: null, start_line: null, end_line: null, valid: false,
        reason: 'external_dependency', package: 'router', version: '^2.2.0', ecosystem: 'npm', manifest_path: 'package.json',
        manifest_line: 57,
      },
      { text: 'package.json:L57', file_path: 'package.json', start_line: 57, end_line: 57, valid: true },
    ],
  })]]);
  await page.goto('/app/r/cal.com');
  await ask(page, 'What does the root index.js file load?');

  const prose = page.locator('.prose-answer').last();
  const external = prose.locator('[data-reference-status="external"]');
  await expect(external).toContainText('node_modules/router/index.js');
  await expect(external).toHaveAttribute('title', /external package router \^2\.2\.0 \(package\.json:57\)/);
  // A path only named like the package is still flagged, with the package as a hint.
  const hinted = prose.locator('[data-reference-status="unverified"]');
  await expect(hinted).toContainText('lib/router/index.js');
  await expect(hinted).toHaveAttribute('title', /not in the indexed snapshot; a declared external package has this name: router \^2\.2\.0/);
  await expect(page.getByText('This answer names a file that is not in the indexed code')).toBeVisible();
  const check = page.locator('[data-slot="answer-check"]').last();
  await expect(check.locator('li', { hasText: 'lib/router/index.js' }))
    .toContainText('not in the indexed snapshot; a declared external package has this name: router ^2.2.0 (package.json:57)');
  await expect(check.locator('li', { hasText: 'node_modules/router/index.js' }))
    .toContainText('not in this repository: external package router ^2.2.0 (package.json:57)');
  await expect(check.getByRole('button', { name: 'Open package.json:57' }).first()).toBeVisible();

  // The package path opens the manifest line that declares the package.
  await external.click();
  await expect(page.getByRole('complementary', { name: 'File package.json' }).first()).toBeVisible();
  expect(opened).toContain('package.json');

  // In Sources, the imported definition says what loaded it and opens at its line.
  await page.getByRole('button', { name: 'Back to sources' }).click();
  const sources = page.getByRole('complementary', { name: 'Sources' });
  const row = sources.getByRole('button', { name: /Open lib\/express\.js at L36–56/ });
  await expect(row).toContainText('Imported definition');
  await expect(row).toContainText('loaded by index.js:11');
  await expect(sources.getByRole('button', { name: /Open package\.json at L57/ })).toContainText('External package');
  await row.click();
  const viewer = page.getByRole('complementary', { name: 'File lib/express.js' }).first();
  await expect(viewer).toBeVisible();
  await expect(viewer.getByRole('button', { name: 'Cited lines' })).toHaveAttribute('title', /36/);
  expect(opened).toContain('lib/express.js');
});

test('the sources under an answer show badges, a correct absence is worded as such, and a manifest opened from a package is labelled (round 4)', async ({ page }) => {
  await mockApi(page);
  const source = (file_path, start_line, end_line, method, reason) => ({
    file_path, start_line, end_line, language: 'javascript', content: '', symbols: [], cited_in_answer: true,
    retrieval_methods: [method], retrieval_reasons: [reason],
    github_url: `https://github.com/calcom/cal.com/blob/${SHA}/${file_path}#L${start_line}-L${end_line}`,
  });
  const answer = [
    '## Direct answer',
    'Both files are absent from this repository: `lib/middleware/init.js` is not in this repository, and',
    '`lib/router/layer.js` is not in this repository either.',
    'Routing comes from the external `router` package, required at `lib/application.js:L26`.',
  ].join('\n');
  await routeStream(page, () => [['done', done({
    answer,
    citations: [
      source('lib/application.js', 26, 26, 'external_package', 'Imports the external package router ^2.2.0 (package.json:57)'),
      source('lib/view.js', 52, 95, 'imported_definition',
        'Imported definition: default export `View`, loaded by lib/application.js:18 (`./view`); exported at lib/view.js:36'),
    ],
    answer_references: [
      { text: 'lib/middleware/init.js', file_path: null, start_line: null, end_line: null, valid: false, reason: 'not_in_index', stated_absent: true },
      {
        text: 'lib/router/layer.js', file_path: null, start_line: null, end_line: null, valid: false, reason: 'not_in_index',
        stated_absent: true, package_hint: 'name', package: 'router', version: '^2.2.0', ecosystem: 'npm',
        manifest_path: 'package.json', manifest_line: 57,
      },
      { text: 'lib/application.js:L26', file_path: 'lib/application.js', start_line: 26, end_line: 26, valid: true },
    ],
  })]]);
  await page.goto('/app/r/cal.com');
  await ask(page, 'I think lib/middleware/init.js and lib/router/layer.js handle request setup — explain them.');

  // The paths are still listed, but the answer is not called unbacked: it says they are absent.
  const notice = page.getByText('This answer names 2 files that are not in the indexed code');
  await expect(notice).toBeVisible();
  const box = notice.locator('xpath=../..');
  await expect(box).toContainText('lib/middleware/init.js');
  await expect(box).toContainText('The answer itself says they are not in this repository, and the index agrees.');
  await expect(box).not.toContainText('not backed by the repository');

  // The sources under the answer carry the same badge and reason as the panel.
  await page.locator('[data-slot="streaming-text-sources-trigger"]').last().click();
  const list = page.locator('[data-slot="streaming-text-sources"]').last();
  const view = list.locator('li', { hasText: 'lib/view.js' });
  await expect(view.locator('[data-slot="source-badge"]')).toHaveText('Imported definition');
  await expect(view.locator('[data-slot="source-detail"]')).toContainText('loaded by lib/application.js:18');
  await expect(list.locator('li', { hasText: 'lib/application.js:L26' }).locator('[data-slot="source-badge"]')).toHaveText('External package');

  // A manifest line opened from a package hint is the manifest, not "Cited lines".
  const check = page.locator('[data-slot="answer-check"]').last();
  await check.getByRole('button', { name: 'Open package.json:57' }).first().click();
  const viewer = page.getByRole('complementary', { name: 'File package.json' }).first();
  await expect(viewer).toBeVisible();
  await expect(viewer.getByRole('button', { name: 'Package manifest' })).toBeVisible();
  await expect(viewer.getByRole('button', { name: 'Cited lines' })).toHaveCount(0);
});

test('on a phone the sources keep their line ranges, and a guessed line says where the name really is (round 5)', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockApi(page);
  const longPath = 'packages/features/bookings/lib/handleConfirmation/internal/confirmation-errors.ts';
  const answer = [
    '## Direct answer',
    `\`BookingError\` is defined in \`${longPath}:L40-L52\`.`,
    `- \`${longPath}:L1\` — \`ConfirmationError\``,
  ].join('\n');
  await routeStream(page, () => [['done', done({
    answer,
    citations: [{
      file_path: longPath, start_line: 40, end_line: 52, language: 'typescript', content: '', symbols: [],
      cited_in_answer: true, retrieval_methods: ['imported_definition'],
      retrieval_reasons: ['Imported definition: `BookingError`, loaded by packages/features/bookings/index.ts:3'],
      github_url: `https://github.com/calcom/cal.com/blob/${SHA}/${longPath}#L40-L52`,
    }],
    answer_references: [
      { text: `${longPath}:L40-L52`, file_path: longPath, start_line: 40, end_line: 52, valid: true },
      { text: `${longPath}:L1`, file_path: longPath, start_line: 1, end_line: 1, valid: false,
        reason: 'range_outside_evidence', declared_at: { name: 'ConfirmationError', line: 61 } },
    ],
  })]]);
  await page.goto('/app/r/cal.com');
  await ask(page, 'Where are the booking error classes defined?');

  await page.locator('[data-slot="streaming-text-sources-trigger"]').last().click();
  const list = page.locator('[data-slot="streaming-text-sources"]').last();
  const range = list.locator('[data-slot="source-range"]').first();
  await expect(range).toHaveText(':L40–52');
  await expect(range).toBeVisible();
  const box = await range.boundingBox();
  expect(box.x + box.width).toBeLessThanOrEqual(390);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);

  const check = page.locator('[data-slot="answer-check"]').last();
  await expect(check).toContainText('wrong lines: ConfirmationError is declared at line 61 of this file');
});

test('a manifest source opens as the package manifest, and a phone keeps the file name whole (round 6)', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockApi(page);
  const source = (file_path, start_line, end_line, method, reason) => ({
    file_path, start_line, end_line, language: 'text', content: '', symbols: [], cited_in_answer: true,
    retrieval_methods: [method], retrieval_reasons: [reason],
    github_url: `https://github.com/calcom/cal.com/blob/${SHA}/${file_path}#L${start_line}-L${end_line}`,
  });
  const definition = 'packages/features/bookings/lib/handleConfirmation/internal/proxy-environment-helpers.ts';
  await routeStream(page, () => [['done', done({
    answer: `## Direct answer\nIt comes from \`${definition}:L30-L76\`, declared in \`package.json:L41\`.`,
    citations: [
      source(definition, 30, 76, 'imported_definition', 'Imported definition: `getEnvironmentProxies`, loaded by a.ts:49'),
      source('package.json', 41, 41, 'external_package', 'External package declared in the manifest: debug ^4.4.0 (package.json:41)'),
    ],
    answer_references: [
      { text: `${definition}:L30-L76`, file_path: definition, start_line: 30, end_line: 76, valid: true },
      { text: 'package.json:L41', file_path: 'package.json', start_line: 41, end_line: 41, valid: true },
    ],
  })]]);
  await page.goto('/app/r/cal.com');
  await ask(page, 'Where do the proxy helpers come from?');

  await page.locator('[data-slot="streaming-text-sources-trigger"]').last().click();
  const list = page.locator('[data-slot="streaming-text-sources"]').last();
  // The folder is cut, never the file name.
  const name = list.locator('[data-slot="source-name"]').first();
  await expect(name).toHaveText('proxy-environment-helpers.ts');
  const nameBox = await name.boundingBox();
  expect(await name.evaluate((element) => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
  expect(nameBox.x + nameBox.width).toBeLessThanOrEqual(390);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);

  // Opened from the source row under the answer, the manifest line is the manifest.
  await list.locator('li', { hasText: 'package.json' }).first().locator('a, button').first().click();
  const viewer = page.getByRole('complementary', { name: 'File package.json' }).first();
  await expect(viewer).toBeVisible();
  await expect(viewer.getByRole('button', { name: 'Package manifest' })).toBeVisible();
  await expect(viewer.getByRole('button', { name: 'Cited lines' })).toHaveCount(0);
});

test('on a phone a retrieved row keeps its range clear of the badge and its file name whole; partial windows are marked (round 7)', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await mockApi(page);
  const source = (file_path, start_line, end_line, method, reason, cited, extra = {}) => ({
    file_path, start_line, end_line, language: 'javascript', content: '', symbols: [], cited_in_answer: cited,
    retrieval_methods: [method], retrieval_reasons: [reason],
    github_url: `https://github.com/calcom/cal.com/blob/${SHA}/${file_path}#L${start_line}-L${end_line}`, ...extra,
  });
  await routeStream(page, () => [['done', done({
    answer: '## Direct answer\n`HTTPAdapter` is declared at `src/requests/adapters.py:L158-L197`.',
    citations: [
      source('src/requests/adapters.py', 158, 197, 'imported_definition',
        'Imported definition: `HTTPAdapter`, loaded by src/requests/sessions.py:21 (`.adapters`); partial: lines 158-197 of the declaration\'s 158-748',
        true, { declaration_span: [158, 748] }),
      source('lib/application.js', 481, 590, 'requested_file', 'Explicit file path requested in the question', false),
      source('lib/application.js', 261, 480, 'requested_file', 'Explicit file path requested in the question', false),
      source('lib/utils.js', 130, 152, 'imported_definition',
        'Imported definition: `compileETag`, loaded by lib/application.js:21 (`./utils`)', false),
    ],
    answer_references: [
      { text: 'src/requests/adapters.py:L158-L197', file_path: 'src/requests/adapters.py', start_line: 158, end_line: 197, valid: true },
    ],
  })]]);
  await page.goto('/app/r/cal.com');
  await ask(page, 'Where is HTTPAdapter defined?');

  await page.locator('[data-slot="streaming-text-sources-trigger"]').last().click();
  const list = page.locator('[data-slot="streaming-text-sources"]').last();
  const rows = list.locator('li');
  await expect(rows).toHaveCount(4);
  const measured = await rows.evaluateAll((items) => items.map((item) => {
    const box = (slot) => item.querySelector(`[data-slot="${slot}"]`)?.getBoundingClientRect() ?? null;
    const name = item.querySelector('[data-slot="source-name"]');
    const folder = item.querySelector('[data-slot="source-folder"]');
    const folderShown = Boolean(folder) && folder.getBoundingClientRect().width > 0;
    return {
      name: name?.textContent,
      nameWhole: name ? name.scrollWidth <= name.clientWidth + 1 : false,
      range: box('source-range'),
      labels: ['source-badge', 'source-partial', 'source-domain'].map(box).filter(Boolean),
      // A folder shown in a few pixels reads as part of the name ("lapplication.js").
      folderStub: folderShown && folder.scrollWidth > folder.clientWidth + 1 && folder.clientWidth < 24,
    };
  }));
  for (const row of measured) {
    expect(row.nameWhole, row.name).toBe(true);
    expect(row.folderStub, row.name).toBe(false);
    for (const label of row.labels) {
      // The range never runs under a badge on the same line.
      const sameLine = label.top < row.range.bottom && row.range.top < label.bottom;
      if (sameLine) expect(row.range.right, row.name).toBeLessThanOrEqual(label.left);
    }
    expect(row.range.right).toBeLessThanOrEqual(390);
  }
  expect(measured.map((row) => row.name)).toEqual(['adapters.py', 'application.js', 'application.js', 'utils.js']);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);

  // A partial definition window says so in the list and in the viewer.
  const partialRow = rows.filter({ hasText: 'adapters.py' }).first();
  await expect(partialRow.locator('[data-slot="source-partial"]')).toHaveText('Partial');
  await expect(rows.filter({ hasText: 'utils.js' }).locator('[data-slot="source-partial"]')).toHaveCount(0);
  await partialRow.locator('a, button').first().click();
  const viewer = page.getByRole('complementary', { name: 'File src/requests/adapters.py' }).first();
  await expect(viewer).toBeVisible();
  await expect(viewer.getByRole('button', { name: 'Partial definition (lines 158–197 of 158–748)' })).toBeVisible();
});

test('at 375 px a very long file name truncates so its line range stays on screen (review 3)', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await mockApi(page);
  const longName = 'tests/test_session_interface_custom_serializer_roundtrip_with_previous_exception_handling.py';
  const source = (file_path, start_line, end_line, method, reason, cited) => ({
    file_path, start_line, end_line, language: 'python', content: '', symbols: [], cited_in_answer: cited,
    retrieval_methods: [method], retrieval_reasons: [reason],
    github_url: `https://github.com/calcom/cal.com/blob/${SHA}/${file_path}#L${start_line}-L${end_line}`,
  });
  await routeStream(page, () => [['done', done({
    answer: `## Direct answer\nThe test is at \`${longName}:L1040-L1188\`.`,
    citations: [
      source(longName, 1040, 1188, 'keyword', '', true),
      source(longName, 12, 96, 'paired_test', 'Test file paired by name with code the question names', false),
    ],
    answer_references: [
      { text: `${longName}:L1040-L1188`, file_path: longName, start_line: 1040, end_line: 1188, valid: true },
    ],
  })]]);
  await page.goto('/app/r/cal.com');
  await ask(page, 'Which test covers the serializer round trip?');

  await page.locator('[data-slot="streaming-text-sources-trigger"]').last().click();
  const list = page.locator('[data-slot="streaming-text-sources"]').last();
  const rows = list.locator('li');
  await expect(rows).toHaveCount(2);
  const ranges = list.locator('[data-slot="source-range"]');
  await expect(ranges.first()).toHaveText(':L1040–1188');
  for (const range of await ranges.all()) {
    await expect(range).toBeVisible();
    const box = await range.boundingBox();
    expect(box.x + box.width).toBeLessThanOrEqual(375);
  }
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(375);
});

test('with a file open at 1400 px the chat header keeps its name and status, and Send stays on the controls row (round 8)', async ({ page }) => {
  await page.setViewportSize({ width: 1400, height: 900 });
  await mockApi(page);
  const source = (file_path, start_line, end_line, method, reason) => ({
    file_path, start_line, end_line, language: 'text', content: '', symbols: [], cited_in_answer: true,
    retrieval_methods: [method], retrieval_reasons: [reason],
    github_url: `https://github.com/calcom/cal.com/blob/${SHA}/${file_path}#L${start_line}-L${end_line}`,
  });
  await routeStream(page, () => [['done', done({
    answer: '## Direct answer\nIt is declared in `package.json:L41`.',
    citations: [source('package.json', 41, 41, 'external_package', 'External package declared in the manifest: debug ^4.4.0 (package.json:41)')],
    answer_references: [{ text: 'package.json:L41', file_path: 'package.json', start_line: 41, end_line: 41, valid: true }],
  })]]);
  await page.goto('/app/r/cal.com');
  await ask(page, 'Which version of debug is used?');
  await page.locator('[data-slot="streaming-text-sources-trigger"]').last().click();
  const list = page.locator('[data-slot="streaming-text-sources"]').last();
  await list.locator('li', { hasText: 'package.json' }).first().locator('a, button').first().click();
  await expect(page.getByRole('complementary', { name: 'File package.json' }).first()).toBeVisible();

  // The repository name is whole and the status badge is shown.
  const title = page.getByRole('heading', { level: 1, name: 'cal.com' });
  await expect(title).toBeVisible();
  expect(await title.evaluate((element) => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
  // The status badge (beside the name, or under it in a narrow header) is shown whole.
  const header = title.locator('xpath=ancestor::div[contains(@class, "@container")][1]');
  const badges = await header.getByText(/^Ready/).evaluateAll((elements) => elements
    .filter((element) => element.getClientRects().length && getComputedStyle(element).visibility !== 'hidden')
    .map((element) => element.scrollWidth <= element.clientWidth + 1 && element.getBoundingClientRect().width > 20));
  expect(badges.length).toBeGreaterThan(0);
  expect(badges.every(Boolean)).toBe(true);

  // Send shares a row with the Ask / Edit & PR control.
  const send = page.getByRole('button', { name: 'Send question' });
  const askMode = page.getByRole('radio', { name: /Ask/ });
  const [sendBox, askBox] = [await send.boundingBox(), await askMode.boundingBox()];
  expect(Math.abs((sendBox.y + sendBox.height / 2) - (askBox.y + askBox.height / 2))).toBeLessThanOrEqual(8);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(1400);
});
