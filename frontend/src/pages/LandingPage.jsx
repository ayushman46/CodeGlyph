import { useMemo } from 'react';
import { Link } from 'react-router-dom';
import { Check, X } from 'lucide-react';
import GoogleSignInButton from '../components/GoogleSignInButton';
import useStore from '../store/useStore';

/*
 * Landing page in the "stone" style: a warm canvas, a serif headline over a
 * faint field of code glyphs, dark pill actions, and a preview of the product
 * (an answer, the cited code, its reference check and a blast radius).
 *
 * Copy rules (research/codeglyph-premium-launch/CLAIM_VERIFICATION.md):
 * product sentences use the approved wording, no internal test numbers are
 * shown as headlines, and "checked" always means where an answer points,
 * never whether it is right. The before/after cards quote recorded outputs
 * (express at 43fca52); the hero preview is labelled illustrative.
 */

/* The primary pill. accent-ink keeps the label at AA in both themes. */
const PILL = 'inline-flex h-12 items-center gap-2 rounded-full bg-accent px-7 font-mono text-[13.5px] font-medium text-accent-ink shadow-[inset_0_1px_0_rgba(255,255,255,0.16),0_0_0_3px_var(--color-canvas),0_0_0_4px_var(--color-line-strong)] transition-[background-color] duration-(--duration-fast) hover:bg-accent-strong focus-visible:outline-offset-[5px]';
const PILL_QUIET = 'inline-flex h-12 items-center rounded-full border border-line-strong/70 bg-surface-3/70 px-7 font-mono text-[13.5px] font-medium text-ink-2 transition-[background-color,color] duration-(--duration-fast) hover:bg-surface-3 hover:text-ink';

/* GoogleSignInButton renders the "secondary" Button; these overrides turn it
   into the same dark pill. The Google "G" sits on its own white disc, as
   Google's branding asks for on coloured buttons. A failed sign-in is
   reported once, by GoogleSignInButton's own toast, never inline here. */
const GOOGLE_PILL = [
  'h-12! rounded-full! border-transparent! bg-accent! pl-2! pr-6! gap-3! font-mono! text-[13.5px]! text-accent-ink!',
  'shadow-[inset_0_1px_0_rgba(255,255,255,0.16),0_0_0_3px_var(--color-canvas),0_0_0_4px_var(--color-line-strong)]!',
  'aria-busy:pl-6! aria-busy:gap-2.5!',
  'not-disabled:hover:bg-accent-strong! not-disabled:active:bg-accent-strong! focus-visible:outline-offset-[5px]',
  '[&>svg:not(.animate-spin)]:box-content [&>svg:not(.animate-spin)]:rounded-full [&>svg:not(.animate-spin)]:bg-white [&>svg:not(.animate-spin)]:p-2',
].join(' ');

/* Only ever the first name: the email address must not appear in large-ish
   text on a page people screenshot and screen-share. */
const firstName = (user) => {
  const full = user?.user_metadata?.full_name;
  return typeof full === 'string' ? full.trim().split(/\s+/)[0] : '';
};

/* Repositories we have indexed and questioned ourselves (progress.md). */
const TRIED_ON = ['express', 'ky', 'flask', 'httpx', 'requests', 'click'];

/* A deterministic field of code glyphs (seeded, so it never shifts between
   renders or hydrations). Purely decorative. */
const GLYPHS = ['{', '}', '=>', 'import', 'def', '::', '()', '[]', 'const', 'fn', '</>', '#', '//', '==', '&&', 'return', 'self', 'λ', '|>', '..'];
const glyphText = () => {
  let seed = 7;
  const rand = () => { seed = (seed * 16807) % 2147483647; return seed / 2147483647; };
  const rows = [];
  for (let r = 0; r < 64; r += 1) {
    let line = '';
    while (line.length < 260) line += rand() < 0.46 ? ' '.repeat(1 + Math.floor(rand() * 4)) : GLYPHS[Math.floor(rand() * GLYPHS.length)];
    rows.push(line);
  }
  return rows.join('\n');
};

/* Real lines 98-111 of express lib/response.js at 43fca52 (first four shown). */
const CODE = [
  [98, <><span className="font-medium text-ink">res</span>.links = <span className="font-medium text-ink">function</span>(links) {'{'}</>],
  [99, <>{'  '}<span className="font-medium text-ink">var</span> link = <span className="font-medium text-ink">this</span>.get(<span className="text-success">{"'Link'"}</span>) || <span className="text-success">{"''"}</span>;</>],
  [100, <>{'  '}<span className="font-medium text-ink">if</span> (link) link += <span className="text-success">{"', '"}</span>;</>],
  [101, <>{'  '}<span className="font-medium text-ink">return this</span>.set(<span className="text-success">{"'Link'"}</span>, link + …</>],
];

const Float = ({ className = '', children }) => (
  <div className={`absolute hidden rounded-xl border border-line-strong/80 bg-surface p-4 shadow-[0_24px_50px_-24px_rgba(0,0,0,0.35)] min-[1400px]:block ${className}`}>
    {children}
  </div>
);

const FloatTitle = ({ children, aside }) => (
  <div className="mb-2.5 flex items-center justify-between font-mono text-[11.5px] font-medium tracking-wide text-ink-2">
    <span>{children}</span>{aside && <span className="text-success">{aside}</span>}
  </div>
);

/** The product preview under the hero: an answer window with three cards. */
const ProductPreview = () => (
  <div className="relative mx-auto mt-14 w-full max-w-[1240px] sm:mt-16" aria-label="Illustrative preview of a CodeGlyph answer" role="img">
    <div className="relative mx-auto w-full max-w-[700px] overflow-hidden rounded-t-2xl border border-b-0 border-line-strong/80 bg-surface text-left shadow-[0_40px_80px_-30px_rgba(0,0,0,0.35)]">
      <div className="flex h-10 items-center gap-1.5 border-b border-line bg-surface-2 px-3.5">
        <i className="h-2.5 w-2.5 rounded-full bg-line-strong" /><i className="h-2.5 w-2.5 rounded-full bg-line-strong" /><i className="h-2.5 w-2.5 rounded-full bg-line-strong" />
        <span className="ml-4 truncate font-mono text-[12px] text-ink-3">codeglyph / expressjs/express</span>
        <span className="ml-auto rounded-md border border-line-strong px-1.5 font-mono text-[10.5px] text-ink-3">⌘K</span>
      </div>
      <div className="flex min-h-[330px]">
        <div className="hidden w-[168px] shrink-0 border-r border-line px-3.5 py-4 font-mono text-[12px] leading-[2] text-ink-2 sm:block">
          <div className="text-[10.5px] tracking-[0.15em] text-ink-3">EXPLORER</div>
          <div>▾ lib</div>
          <div className="pl-3.5">application.js</div>
          <div className="pl-3.5">request.js</div>
          <div className="ml-1.5 rounded-md bg-surface-3 pl-2 text-ink">response.js</div>
          <div className="pl-3.5">view.js</div>
          <div>▸ test</div>
          <div>package.json</div>
        </div>
        <div className="min-w-0 flex-1 px-5 py-5 sm:px-6">
          <div className="ml-auto w-fit max-w-[92%] rounded-2xl rounded-br-md bg-accent px-4 py-2.5 text-[13.5px] text-accent-ink">
            Where is <code className="font-mono text-[12.5px]">res.links()</code> defined, and what does it do?
          </div>
          <p className="mt-5 text-[14px] leading-[1.7] text-ink-2">
            <code className="rounded bg-surface-3 px-1 font-mono text-[12.5px]">res.links()</code> is defined in{' '}
            <span className="whitespace-nowrap rounded-md border border-success/30 bg-success-soft px-1.5 py-0.5 font-mono text-[12px] font-medium text-success">lib/response.js · 98–111</span>.
            It sets the HTTP <code className="rounded bg-surface-3 px-1 font-mono text-[12.5px]">Link</code> header by merging any existing value with new entries built from an object of relation names and URLs.
          </p>
          <div className="mt-5 flex flex-wrap items-center gap-x-3 gap-y-1 rounded-xl border border-success/30 bg-success-soft px-4 py-3">
            <span className="inline-flex items-center gap-1.5 font-mono text-[12.5px] font-medium text-success"><Check className="h-3.5 w-3.5" aria-hidden="true" /> References found in the indexed code</span>
            <span className="text-[12px] text-ink-3">This checks where the answer points, not what it says about that code.</span>
          </div>
        </div>
      </div>
    </div>

    <Float className="left-[calc(50%-680px)] top-24 w-[300px] -rotate-[2.5deg]">
      <FloatTitle aside="98–111">lib/response.js</FloatTitle>
      <pre className="overflow-hidden rounded-lg border-l-[3px] border-success bg-surface-2 px-3 py-2.5 font-mono text-[11.5px] leading-[1.75] text-ink-2">
        {CODE.map(([n, line]) => (
          <div key={n}><span className="inline-block w-7 text-ink-3/70">{n}</span>{line}</div>
        ))}
        <div><span className="inline-block w-7 text-ink-3/70">111</span>{'};'}</div>
      </pre>
    </Float>

    <Float className="left-[calc(50%+384px)] top-0 w-[290px] rotate-[2deg]">
      <FloatTitle>Reference check</FloatTitle>
      {[['lib/response.js', 'file'], ['98–111', 'lines'], ['res.links', 'code name']].map(([ref, kind]) => (
        <div key={ref} className="flex items-center justify-between border-t border-line py-1.5 font-mono text-[12px] text-success">
          <span className="inline-flex items-center gap-1.5"><Check className="h-3.5 w-3.5" aria-hidden="true" />{ref}</span>
          <span className="text-[11px] text-ink-3">{kind}</span>
        </div>
      ))}
      <div className="-mx-2 mt-1 flex items-center justify-between rounded-md bg-danger-soft px-2 py-1.5 font-mono text-[12px] text-danger">
        <span className="inline-flex items-center gap-1.5"><X className="h-3.5 w-3.5" aria-hidden="true" />lib/router/index.js</span>
        <span className="text-[11px]">not in index</span>
      </div>
      <p className="mt-2 text-[11px] leading-snug text-ink-3">File paths that aren&rsquo;t in the indexed code get flagged.</p>
    </Float>

    <Float className="left-[calc(50%+400px)] top-[196px] w-[262px] -rotate-[1.5deg]">
      <FloatTitle>Blast radius · ky</FloatTitle>
      <svg width="100%" height="90" viewBox="0 0 210 90" aria-hidden="true">
        <g className="stroke-line-strong" strokeWidth="1">
          <line x1="105" y1="45" x2="45" y2="18" /><line x1="105" y1="45" x2="45" y2="72" /><line x1="105" y1="45" x2="165" y2="16" />
          <line x1="105" y1="45" x2="172" y2="58" /><line x1="105" y1="45" x2="120" y2="84" /><line x1="45" y1="18" x2="14" y2="38" /><line x1="165" y1="16" x2="198" y2="34" />
        </g>
        <g className="fill-ink-3"><circle cx="45" cy="18" r="5" /><circle cx="45" cy="72" r="5" /><circle cx="165" cy="16" r="5" /><circle cx="172" cy="58" r="5" /><circle cx="120" cy="84" r="5" /></g>
        <g className="fill-line-strong"><circle cx="14" cy="38" r="4" /><circle cx="198" cy="34" r="4" /></g>
        <circle cx="105" cy="45" r="9" className="fill-ink" />
      </svg>
      <p className="mt-1.5 font-mono text-[11px] leading-relaxed text-ink-3">
        <b className="font-medium text-ink">7</b> import it directly · <b className="font-medium text-ink">64</b> more reach it · <b className="font-medium text-ink">37</b> test files
      </p>
    </Float>

    <p className="mt-3 text-center font-mono text-[10.5px] tracking-wide text-ink-3">Illustrative preview</p>
  </div>
);

const STEPS = [
  ['i.', 'Paste', 'Any public GitHub URL. Nothing to clone, no IDE. Keyword search is ready first.'],
  ['ii.', 'Start here', 'The entry file, the commands and a reading path. Each item opens the line it came from.'],
  ['iii.', 'Ask', 'Plain-English answers that cite the files and line ranges they come from.'],
  ['iv.', 'Check', 'Each answer’s file and line references are checked against the indexed code.'],
  ['v.', 'Change → PR', 'See which files import a file, review the diff, then open a pull request.'],
];

const FACTS = [
  ['Exact commit', 'Citations open the exact lines, pinned to the indexed commit.'],
  ['3 levels', 'Change impact follows importers up to three levels deep, plus the tests that reach them.'],
  ['No AI call', 'Start here, code search, ⌘K and change impact run without an AI call.'],
  ['You review', 'Nothing is pushed until you have read the diff and opened the pull request.'],
];

const LandingPage = () => {
  const user = useStore((state) => state.user);
  const name = firstName(user);
  const glyphs = useMemo(glyphText, []);

  return (
    <div className="flex flex-col">
      <main id="main">
        {/* Hero */}
        <section className="relative overflow-hidden px-4 pt-12 sm:px-6 sm:pt-16">
          <div aria-hidden="true" className="glyph-field">{glyphs}</div>
          <div className="relative mx-auto flex w-full max-w-5xl flex-col items-center text-center">
            <p className="inline-flex items-center gap-2.5 rounded-full border border-line-strong/80 bg-surface-2/80 py-1 pl-1 pr-3.5 font-mono text-[12px] text-ink-2 animate-fade-in">
              <span className="rounded-full bg-accent px-2.5 py-0.5 text-[11px] font-medium text-accent-ink">New</span>
              Answers show which references were checked
            </p>

            <h1 className="display-title mt-8 text-[clamp(3rem,1.6rem+5.4vw,6rem)] text-ink animate-rise">
              <span className="block">Understand any codebase.</span>
              <span className="block"><em>Check</em> every citation.</span>
            </h1>

            <p className="mt-6 max-w-[36rem] text-pretty text-[16.5px] leading-[1.6] text-ink-2 sm:mt-7 sm:text-[17.5px]">
              Paste a public GitHub link and ask in plain English. Answers cite the files and line ranges they come from, and each reference is checked against the indexed code.
            </p>

            <div className="mt-9 flex flex-wrap items-center justify-center gap-3">
              {user ? (
                <Link to="/app" className={PILL}>Open your workspace <span aria-hidden="true">›</span></Link>
              ) : (
                <GoogleSignInButton size="lg" label="Continue with Google" className={GOOGLE_PILL} />
              )}
              <Link to="/platform" className={PILL_QUIET}>See how it works</Link>
            </div>

            <p className="mt-4 text-[13px] text-ink-3">
              {user ? (
                name ? `Signed in as ${name}` : 'You are signed in'
              ) : (
                <>
                  Free plan<span className="sr-only">.</span>
                  <span aria-hidden="true" className="px-1.5">·</span>
                  No card needed
                </>
              )}
            </p>

            <div className="mt-10 flex flex-wrap items-center justify-center gap-x-9 gap-y-2 sm:mt-12">
              <span className="font-mono text-[10.5px] tracking-[0.18em] text-ink-3">TRIED ON</span>
              {TRIED_ON.map((repo) => (
                <span key={repo} className="font-mono text-[17px] font-medium tracking-tight text-ink-3/90">{repo}</span>
              ))}
            </div>
          </div>
          <ProductPreview />
        </section>

        {/* The problem */}
        <section aria-labelledby="problem-title" className="border-t border-line px-4 py-20 sm:px-6 sm:py-28">
          <div className="mx-auto max-w-6xl">
            <p className="eyebrow text-center">The problem</p>
            <h2 id="problem-title" className="section-title mt-4 text-center text-[2.4rem] text-ink sm:text-[3.6rem]">
              AI sounds certain. <em className="text-ink-2">Code is the only proof.</em>
            </h2>
            <div className="mt-12 grid gap-6 md:grid-cols-2 md:gap-8">
              <article className="relative overflow-hidden rounded-2xl border border-line bg-surface-2 p-6 sm:p-8">
                <span className="mb-4 inline-block rotate-3 sm:absolute sm:right-5 sm:top-5 sm:mb-0 rounded-full border-[1.5px] border-danger px-3 py-1 font-mono text-[11px] font-medium tracking-wider text-danger"><span aria-hidden="true">✗ </span>NOT IN THE CODE</span>
                <p className="font-mono text-[11px] tracking-[0.14em] text-ink-3">AI CHAT, WITHOUT THE REPOSITORY</p>
                <blockquote className="font-display mt-4 pr-6 text-[1.7rem] leading-[1.15] text-ink sm:text-[2rem]">
                  &ldquo;The error message code for res.links() is in lib/response.js, line 841.&rdquo;
                </blockquote>
                <pre className="mt-5 whitespace-pre-wrap break-words rounded-xl bg-surface-3/70 px-4 py-3 font-mono text-[12.5px] leading-[1.7] text-ink-2">{`line 841 → inside res.redirect
"links() requires a link object" → no such check exists`}</pre>
              </article>
              <article className="relative overflow-hidden rounded-2xl border border-line bg-surface p-6 sm:p-8">
                <span className="mb-4 inline-block sm:absolute sm:right-5 sm:top-5 sm:mb-0 rounded-full border-[1.5px] border-success px-3 py-1 font-mono text-[11px] font-medium tracking-wider text-success"><span aria-hidden="true">✓ </span>FOUND IN THE CODE</span>
                <p className="font-mono text-[11px] tracking-[0.14em] text-ink-3">CODEGLYPH, READING THE REPOSITORY</p>
                <blockquote className="font-display mt-4 pr-6 text-[1.7rem] leading-[1.15] text-ink sm:text-[2rem]">
                  &ldquo;res.links() is defined in <span className="whitespace-nowrap">lib/response.js:98–111</span>. &hellip; It does not validate its input.&rdquo;
                </blockquote>
                <pre className="mt-5 whitespace-pre-wrap break-words rounded-xl bg-surface-2 px-4 py-3 font-mono text-[12.5px] leading-[1.7] text-ink-2">{`lib/response.js:98–111 → exists at commit 43fca52
no input check → matches the code`}</pre>
              </article>
            </div>
            <p className="mt-4 text-center font-mono text-[11px] text-ink-3">Recorded answers about res.links(), from the same model, expressjs/express at 43fca52.</p>
          </div>
        </section>

        {/* How it works */}
        <section aria-labelledby="steps-title" className="px-4 pb-20 sm:px-6 sm:pb-28">
          <div className="mx-auto max-w-6xl">
            <h2 id="steps-title" className="sr-only">How it works</h2>
            <ol className="grid gap-8 sm:grid-cols-2 lg:grid-cols-5 lg:gap-0">
              {STEPS.map(([n, title, body], i) => (
                <li key={title} className={`lg:px-6 ${i === 0 ? 'lg:pl-0' : 'lg:border-l lg:border-line'}`}>
                  <span aria-hidden="true" className="font-display text-[2.6rem] italic leading-none text-ink-3/60">{n}</span>
                  <h3 className="font-display mt-2 text-[1.6rem] leading-tight text-ink">{title}</h3>
                  <p className="mt-2 text-[14px] leading-relaxed text-ink-2">{body}</p>
                </li>
              ))}
            </ol>

            <dl className="mt-20 grid border-y border-line sm:grid-cols-2 lg:grid-cols-4">
              {FACTS.map(([value, label], i) => (
                <div key={value} className={`px-1 py-8 sm:px-6 ${i > 0 ? 'border-t border-line sm:border-t-0' : ''} ${i % 2 === 1 ? 'sm:border-l sm:border-line' : ''} ${i === 2 ? 'lg:border-l lg:border-line sm:border-t lg:border-t-0' : ''} ${i === 3 ? 'sm:border-t lg:border-t-0' : ''}`}>
                  <dt className="font-display text-[2.6rem] leading-none tracking-tight text-ink">{value}</dt>
                  <dd className="mt-3 text-[13.5px] leading-relaxed text-ink-3">{label}</dd>
                </div>
              ))}
            </dl>

            <div className="mt-20 flex flex-col items-center text-center">
              <h2 className="section-title text-[2.2rem] text-ink sm:text-[3.2rem]">AI made code infinite. <em className="text-ink-2">Make it understandable.</em></h2>
              <div className="mt-8">
                {user ? (
                  <Link to="/app" className={PILL}>Open your workspace <span aria-hidden="true">›</span></Link>
                ) : (
                  <GoogleSignInButton size="lg" label="Start free with Google" className={GOOGLE_PILL} />
                )}
              </div>
            </div>
          </div>
        </section>
      </main>

      <footer className="border-t border-line px-4 py-6 pb-[max(1.5rem,env(safe-area-inset-bottom))] text-center font-mono text-[12px] text-ink-3 sm:px-6">
        <p>&copy; {new Date().getFullYear()} CodeGlyph</p>
      </footer>
    </div>
  );
};

export default LandingPage;
