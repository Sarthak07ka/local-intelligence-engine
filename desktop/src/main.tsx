import { useCallback, useEffect, useState, type FormEvent, type ReactNode } from 'react'
import { createRoot } from 'react-dom/client'
import './workspace.css'

type Run = {id: string; state: string; at: string}
type RunEvent = {state: string; at: string; data: Record<string, unknown>}
type RunDetail = {id: string; events: RunEvent[]; worker_error: string | null}
type Hit = {path: string; start: number; end: number; text: string; symbol: string | null}
type Note = {id: string; scope: string; content: string; provenance: string}
type Source = {id: string; title: string; url: string | null; provenance: string}
type View = 'Repository Study' | 'Command Centre' | 'Code Intelligence' | 'Research Studio' | 'Memory'

const api = '/api/v1'
const terminal = new Set(['failed', 'cancelled', 'awaiting_approval', 'complete', 'paused'])
const views: View[] = ['Repository Study', 'Command Centre', 'Code Intelligence', 'Research Studio', 'Memory']

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(api + path, {
    ...init,
    headers: {'Content-Type': 'application/json', 'X-Lie-Client': 'workspace', ...init?.headers},
  })
  const data = await response.json()
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Check the submitted fields.')
  return data as T
}

function label(status: string) {
  return status.replaceAll('_', ' ').replace(/^./, character => character.toUpperCase())
}

function Status({state}: {state: string}) {
  return <span className="status" data-state={state}><i />{label(state)}</span>
}

function Section({title, aside, children}: {title: string; aside?: ReactNode; children: ReactNode}) {
  return <section className="section">
    <header className="section-head"><h2>{title}</h2>{aside}</header>
    {children}
  </section>
}

type StudyResult = {
  purpose: string; approach: string; findings: {observation: string; action: string; path: string; start: number}[];
  verification: string[]; patch: string; omitted_edits: number; files_discovered: number; files_studied: number;
  input_tokens: number | null; output_tokens: number | null;
}

function RepositoryStudy({report}: {report: (message: string) => void}) {
  const [repository, setRepository] = useState('.')
  const [goal, setGoal] = useState('')
  const [result, setResult] = useState<StudyResult | null>(null)
  const [busy, setBusy] = useState(false)

  async function submit(event: FormEvent) {
    event.preventDefault()
    report('')
    setResult(null)
    setBusy(true)
    try {
      setResult(await request<StudyResult>('/study', {
        method: 'POST',
        body: JSON.stringify({repository, goal}),
      }))
    } catch (error) {
      report((error as Error).message)
    } finally {
      setBusy(false)
    }
  }

  return <div className="primary-column">
    <Section title="Give it a repository and a goal">
      <form className="stack" onSubmit={submit}>
        <label>GitHub link or workspace path<input value={repository} onChange={event => setRepository(event.target.value)} required maxLength={2048} /></label>
        <label>What should it do?<textarea value={goal} onChange={event => setGoal(event.target.value)} required maxLength={4096} placeholder="Explain what this app does, find issues, or propose how to add Google Sign-In." /></label>
        <div className="actions"><button className="primary" disabled={busy}>{busy ? 'Studying repository…' : 'Run study'}</button></div>
        {busy && <p className="muted" role="status">Selecting relevant source and analyzing it with local Ollama.</p>}
      </form>
    </Section>
    {result && <>
      <Section title="What the app does"><p>{result.purpose}</p></Section>
      <Section title="Proposed solution"><p>{result.approach}</p>
        {result.findings.map((finding, index) => <div key={index}>
          <p><code>{finding.path}:{finding.start}</code></p>
          <p>{finding.observation}</p><p>{finding.action}</p>
        </div>)}
      </Section>
      <Section title="Verification">
        <p>Static study. Tests were not run.</p>
        <ul>{result.verification.map((step, index) => <li key={index}>{step}</li>)}</ul>
        <p className="muted">Studied {result.files_studied} excerpts from {result.files_discovered} source and project files.
          {result.input_tokens !== null && result.output_tokens !== null && <> Local model tokens {result.input_tokens} in, {result.output_tokens} out.</>}
        </p>
      </Section>
      {(result.patch || result.omitted_edits > 0) && <Section title="Draft patch">
        {result.patch && <pre className="diff">{result.patch}</pre>}
        {result.omitted_edits > 0 && <p className="muted">{result.omitted_edits} proposed edits could not be matched to the current source.</p>}
      </Section>}
    </>}
  </div>
}

function CommandCentre({report}: {report: (message: string) => void}) {
  const [runs, setRuns] = useState<Run[]>([])
  const [selected, setSelected] = useState('')
  const [events, setEvents] = useState<RunEvent[]>([])
  const [streamVersion, setStreamVersion] = useState(0)
  const [patch, setPatch] = useState('')
  const [busy, setBusy] = useState(false)
  const [fixture, setFixture] = useState(true)
  const [models, setModels] = useState('')
  const [goal, setGoal] = useState('')
  const [repository, setRepository] = useState('.')
  const [artifact, setArtifact] = useState('')
  const refresh = useCallback(async () => setRuns(await request<Run[]>('/runs')), [])
  const state = events.at(-1)?.state ?? runs.find(run => run.id === selected)?.state
  const active = !!selected && (!state || !terminal.has(state)) && busy

  useEffect(() => { refresh().catch(error => report(error.message)) }, [refresh, report])
  useEffect(() => {
    if (!selected) return
    let closed = false
    const stream = new EventSource(api + '/runs/' + selected + '/events')
    const received: RunEvent[] = []
    stream.onmessage = message => {
      const event = JSON.parse(message.data) as RunEvent
      received.push(event)
      if (closed) return
      setEvents([...received])
    }
    stream.addEventListener('done', () => {
      stream.close()
      if (closed) return
      setBusy(false)
      refresh().catch(error => report(error.message))
      const last = received.at(-1)?.state
      if (last && ['awaiting_approval', 'complete'].includes(last)) {
        request<{patch: string}>('/runs/' + selected + '/diff')
          .then(result => { if (!closed) setPatch(result.patch) })
          .catch(error => { if (!closed) report(error.message) })
      }
    })
    stream.addEventListener('worker-error', message => {
      report(JSON.parse((message as MessageEvent).data))
      setBusy(false)
      stream.close()
    })
    stream.onerror = () => {
      stream.close()
      if (closed) return
      request<RunDetail>('/runs/' + selected).then(result => {
        if (closed) return
        setEvents(result.events)
        if (result.worker_error) report(result.worker_error)
      }).catch(error => { if (!closed) report(error.message) })
      setBusy(false)
    }
    return () => { closed = true; stream.close() }
  }, [selected, streamVersion, refresh, report])

  function select(id: string) {
    if (selected === id) return
    setEvents([])
    setPatch('')
    setArtifact('')
    setSelected(id)
  }

  const choice = () => fixture ? {fixture: true} : {
    models: models.split(',').map(value => value.trim()).filter(Boolean),
  }

  async function launch(event: FormEvent) {
    event.preventDefault()
    report('')
    setBusy(true)
    try {
      const run = await request<{id: string}>('/runs', {
        method: 'POST', body: JSON.stringify({...choice(), goal, repository}),
      })
      select(run.id)
    } catch (error) {
      setBusy(false)
      report((error as Error).message)
    }
  }

  async function control(action: 'resume' | 'pause' | 'cancel' | 'approve') {
    report('')
    try {
      const response = await request<{artifact?: string}>('/runs/' + selected + '/' + action, {
        method: 'POST', body: action === 'resume' ? JSON.stringify(choice()) : undefined,
      })
      if (action === 'approve') {
        setArtifact(response.artifact ?? '')
        const detail = await request<RunDetail>('/runs/' + selected)
        setEvents(detail.events)
        await refresh()
      } else if (action === 'resume') {
        setBusy(true)
        setStreamVersion(version => version + 1)
      } else {
        const detail = await request<RunDetail>('/runs/' + selected)
        setEvents(detail.events)
        await refresh()
      }
    } catch (error) {
      report((error as Error).message)
    }
  }

  const evidence = [...events].reverse().find(event => typeof event.data.output === 'string')
  return <div className="command-grid">
    <div className="primary-column">
      <Section title="New repair">
        <form className="stack" onSubmit={launch}>
          <label>Goal<textarea required value={goal} onChange={event => setGoal(event.target.value)} placeholder="Describe the failing behavior and the expected result" maxLength={4096} /></label>
          <div className="form-row">
            <label>Repository path<input required value={repository} onChange={event => setRepository(event.target.value)} /></label>
            <label>Model<select value={fixture ? 'fixture' : 'local'} onChange={event => setFixture(event.target.value === 'fixture')}><option value="fixture">Deterministic fixture</option><option value="local">Local Ollama</option></select></label>
          </div>
          {!fixture && <label>Installed models in fallback order<input required value={models} onChange={event => setModels(event.target.value)} placeholder="model:tag, fallback:tag" /></label>}
          <div className="actions"><button className="primary" disabled={busy}>Start repair <span aria-hidden="true">↗</span></button></div>
        </form>
      </Section>
      <Section title="Execution" aside={state && <Status state={state} />}>
        {!selected ? <p className="muted empty">Start a repair or select a run to inspect its evidence.</p> : <>
          <div className="subhead"><code>{selected}</code><div className="actions">
            {active && <><button onClick={() => control('pause')}>Pause</button><button onClick={() => control('cancel')}>Cancel</button></>}
            {!busy && state && (state === 'paused' || (!terminal.has(state) && state !== 'received')) && <button onClick={() => control('resume')}>Resume</button>}
            {!active && state === 'awaiting_approval' && <button className="primary" onClick={() => control('approve')}>Approve export</button>}
          </div></div>
          <ol className="timeline">{events.map((event, index) => <li key={index}>
            <i /><div><strong>{label(event.state)}</strong>
            {typeof event.data.plan === 'string' && <p>{event.data.plan}</p>}
            {typeof event.data.hypothesis === 'string' && <p>{event.data.hypothesis}</p>}
            {typeof event.data.error === 'string' && <p className="error-text">{event.data.error}</p>}</div>
            <time>{event.at.slice(11)}</time>
          </li>)}</ol>
          {evidence && <details open><summary>Test output</summary><pre>{String(evidence.data.output)}</pre></details>}
          {patch && <details open><summary>Verified diff</summary><pre className="diff">{patch.split('\n').map((line, index) => <span key={index} data-kind={line.startsWith('+') ? 'add' : line.startsWith('-') ? 'remove' : undefined}>{line}{'\n'}</span>)}</pre></details>}
          {artifact && <p className="muted">Exported to <code>{artifact}</code></p>}
        </>}
      </Section>
    </div>
    <Section title="Run history" aside={<button onClick={() => refresh().catch(error => report(error.message))}>Refresh</button>}>
      {!runs.length && <p className="muted empty">No recorded runs.</p>}
      <ul className="run-list">{runs.map(run => <li key={run.id}>
        <button aria-current={run.id === selected ? 'true' : undefined} onClick={() => { if (!busy) select(run.id) }} disabled={busy && run.id !== selected}>
          <code>{run.id.slice(0, 12)}</code><Status state={run.state} /><time>{run.at}</time>
        </button>
      </li>)}</ul>
    </Section>
  </div>
}

function CodeIntelligence({report}: {report: (message: string) => void}) {
  const [query, setQuery] = useState('')
  const [repository, setRepository] = useState('.')
  const [hits, setHits] = useState<Hit[] | null>(null)

  async function search(event: FormEvent) {
    event.preventDefault()
    report('')
    try {
      setHits(await request<Hit[]>('/search?' + new URLSearchParams({query, repository})))
    } catch (error) { report((error as Error).message) }
  }

  return <Section title="Repository search">
    <form className="form-row" onSubmit={search}>
      <label>Repository path<input required value={repository} onChange={event => setRepository(event.target.value)} /></label>
      <label>Symbol or keyword<input required value={query} onChange={event => setQuery(event.target.value)} /></label>
      <button className="primary">Search</button>
    </form>
    {hits?.length === 0 && <p className="muted">No matching source spans.</p>}
    {hits?.map(hit => <details key={hit.path + hit.start + hit.end + hit.symbol} open>
      <summary>{hit.symbol ?? hit.path} <code>{hit.path}:{hit.start}–{hit.end}</code></summary>
      <pre>{hit.text}</pre>
    </details>)}
  </Section>
}

function ProjectLibrary({view, report}: {view: 'Memory' | 'Research Studio'; report: (message: string) => void}) {
  const [project, setProject] = useState('')
  const [loaded, setLoaded] = useState('')
  const [notes, setNotes] = useState<Note[]>([])
  const [sources, setSources] = useState<Source[]>([])
  const [markdown, setMarkdown] = useState('')
  const [content, setContent] = useState('')
  const [provenance, setProvenance] = useState('')
  const [scope, setScope] = useState('project')
  const path = (id: string) => (view === 'Memory' ? '/memory/' : '/research/') + encodeURIComponent(id)

  async function load(id: string) {
    report('')
    try {
      if (view === 'Memory') setNotes(await request<Note[]>(path(id)))
      else setSources(await request<Source[]>(path(id)))
      setLoaded(id)
      setMarkdown('')
    } catch (error) { report((error as Error).message) }
  }

  async function mutate(action: 'add' | 'delete', id?: string) {
    report('')
    try {
      if (action === 'add') {
        await request(path(loaded), {method: 'POST', body: JSON.stringify({scope, content, provenance})})
        setContent('')
      } else {
        await request(path(loaded) + '/' + id, {method: 'DELETE'})
      }
      await load(loaded)
    } catch (error) { report((error as Error).message) }
  }

  return <Section title={view === 'Memory' ? 'Project notes' : 'Source library'}>
    <form className="form-row" onSubmit={event => {event.preventDefault(); load(project)}}>
      <label>Project<input required value={project} onChange={event => setProject(event.target.value)} /></label>
      <button className="primary">Open project</button>
    </form>
    {loaded && <p className="muted">Project <code>{loaded}</code></p>}
    {loaded && view === 'Memory' && <>
      <ul className="library">{notes.map(note => <li key={note.id}>
        <div><small>{label(note.scope)} · {note.provenance}</small><p>{note.content}</p></div>
        <button onClick={() => mutate('delete', note.id)}>Delete</button>
      </li>)}</ul>
      {notes.length === 0 && <p className="muted">No notes in this project.</p>}
      <form className="stack" onSubmit={event => {event.preventDefault(); mutate('add')}}>
        <label>Note<textarea required value={content} onChange={event => setContent(event.target.value)} /></label>
        <div className="form-row">
          <label>Scope<select value={scope} onChange={event => setScope(event.target.value)}>{['project', 'preference', 'session', 'research'].map(value => <option key={value}>{value}</option>)}</select></label>
          <label>Provenance<input required value={provenance} onChange={event => setProvenance(event.target.value)} /></label>
          <button className="primary">Add note</button>
        </div>
      </form>
    </>}
    {loaded && view === 'Research Studio' && <>
      <ul className="library">{sources.map(source => <li key={source.id}><div>
        <strong>{source.title}</strong><p>{source.provenance}</p>
        {source.url && <a href={source.url} target="_blank" rel="noreferrer">{source.url}</a>}
      </div></li>)}</ul>
      {sources.length === 0 && <p className="muted">No sources imported. Use the research CLI to add evidence.</p>}
      <button onClick={async () => {
        try { setMarkdown((await request<{markdown: string}>(path(loaded) + '/report')).markdown) }
        catch (error) { report((error as Error).message) }
      }}>View cited report</button>
      {markdown && <pre>{markdown}</pre>}
    </>}
  </Section>
}

function App() {
  const [view, setView] = useState<View>('Repository Study')
  const [workspace, setWorkspace] = useState('')
  const [error, setError] = useState('')
  useEffect(() => {
    request<{workspace: string}>('/config').then(result => setWorkspace(result.workspace)).catch(error => setError(error.message))
  }, [])
  return <div className="app">
    <aside className="navigation">
      <div className="brand"><span className="mark" aria-hidden="true">◈</span><span>Local Intelligence<br />Engine</span></div>
      <nav aria-label="Workspace sections">{views.map((name, index) => <button key={name} aria-current={view === name ? 'page' : undefined} onClick={() => {setView(name); setError('')}}>
        <span className="nav-icon" aria-hidden="true">{['◈', '⌘', '⌗', '≋', '≡'][index]}</span>{name}
      </button>)}</nav>
      <div className="workspace"><span>Workspace</span><code title={workspace}>{workspace || 'Connecting…'}</code></div>
    </aside>
    <main>
      <header className="page-head"><h1>{view}</h1>{workspace && <Status state="local" />}</header>
      {error && <p className="alert" role="alert">{error}</p>}
      {view === 'Repository Study' && <RepositoryStudy report={setError} />}
      {view === 'Command Centre' && <CommandCentre report={setError} />}
      {view === 'Code Intelligence' && <CodeIntelligence report={setError} />}
      {(view === 'Memory' || view === 'Research Studio') && <ProjectLibrary key={view} view={view} report={setError} />}
    </main>
  </div>
}

createRoot(document.getElementById('root')!).render(<App />)
