import { useEffect, useState, type FormEvent } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api } from "../api";
import BarChart from "../components/BarChart";
import RemoveCompanies, { removedText } from "../components/RemoveCompanies";
import {
  COMPANY_STATUS_LABEL,
  SIZE_LABEL,
  SIZE_SOURCE_LABEL,
  SYSTEM_LABEL,
  boardLabel,
  formatCount,
  formatDate,
  formatDateTime,
} from "../format";
import { useApp, useLoad } from "../state";
import type { Company, CompanyStatus } from "../types";

export default function CompanyPage() {
  const id = Number(useParams().id);
  const { meta, scan, startScan, dataVersion, refresh } = useApp();
  const company = useLoad(() => api.company(id), `${id}|${dataVersion}`);
  const [error, setError] = useState<string | null>(null);
  const [removing, setRemoving] = useState(false);
  const navigate = useNavigate();

  if (company.error) return <p className="error" role="alert">{company.error}</p>;
  if (!company.data) return <p className="loading">Loading…</p>;
  const c = company.data;

  async function patch(change: Parameters<typeof api.patchCompany>[1]) {
    setError(null);
    try {
      company.setData(await api.patchCompany(id, change));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  async function toggleBoard(boardId: number, change: { enabled?: boolean; confirmed?: boolean }) {
    await api.patchBoard(boardId, change);
    company.reload();
  }

  return (
    <article className="company-page">
      <Link to="/companies" className="back">
        All companies
      </Link>
      <header className="job-head">
        <h1>{c.name}</h1>
        <p className="job-sub">
          <span>{c.canadian ? "Canadian company" : "Global company"}</span>
          {c.hq && <span>Based in {c.hq}</span>}
          <Link to={`/?company=${c.id}&include_ignored=1`}>
            {formatCount(c.wanted_open)} matching {c.wanted_open === 1 ? "role" : "roles"}
          </Link>
          <Link to={`/?company=${c.id}&include_ignored=1&all_roles=1`}>
            {formatCount(c.canada_open)} open {c.canada_open === 1 ? "job" : "jobs"} in Canada
          </Link>
          {c.total_open !== null && <span>{formatCount(c.total_open)} worldwide</span>}
          <Link to={`/?company=${c.id}`}>Show its jobs</Link>
          {c.careers_page && (
            <a href={c.careers_page} target="_blank" rel="noreferrer">
              Careers page
            </a>
          )}
        </p>
        {!removing && (
          <button type="button" className="quiet remove-company" onClick={() => setRemoving(true)}>
            Remove from list
          </button>
        )}
      </header>
      {removing && (
        <RemoveCompanies
          companies={[c]}
          onRemoved={(result) => {
            if (result.removed.length) {
              refresh();
              navigate("/companies", { state: { removed: removedText(result) } });
            }
          }}
          onClose={() => setRemoving(false)}
        />
      )}
      {error && <p className="error" role="alert">{error}</p>}

      <div className="job-columns">
        <div className="job-main">
          <section>
            <h2>Job boards</h2>
            <table className="boards">
              <thead>
                <tr>
                  <th scope="col">Board</th>
                  <th scope="col">Last scan</th>
                  <th scope="col" className="num">Open</th>
                  <th scope="col">Scanned</th>
                </tr>
              </thead>
              <tbody>
                {c.boards.map((b) => (
                  <tr key={b.id} className={b.enabled || b.system === "manual" ? "" : "is-closed"}>
                    <td>
                      {boardLabel(b.system, b.slug_or_url)}
                      {!b.confirmed && (
                        <div className="notice small">
                          Matched by name only.{" "}
                          <button type="button" className="link" onClick={() => toggleBoard(b.id, { confirmed: true })}>
                            It's the right company
                          </button>
                        </div>
                      )}
                      {b.last_error && (
                        <div className="error small">
                          {b.failures >= 3 && <strong>Failed {b.failures} scans in a row. </strong>}
                          {b.last_error}
                        </div>
                      )}
                    </td>
                    <td className="nowrap">{formatDateTime(b.last_scanned_at)}</td>
                    <td className="num">{formatCount(b.total_open)}</td>
                    <td>
                      {b.system === "manual" ? (
                        <span className="muted small">Never scanned</span>
                      ) : (
                        <label className="check">
                          <input
                            type="checkbox"
                            checked={b.enabled}
                            onChange={(e) => toggleBoard(b.id, { enabled: e.target.checked })}
                          />
                          {b.enabled ? "Yes" : "No"}
                        </label>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {c.boards.length === 0 && <p className="hint">No job board yet. Add one below to start scanning.</p>}
            <AddBoard company={c} systems={meta?.systems ?? []} onAdded={(updated) => company.setData(updated)} />
            <button
              type="button"
              disabled={scan?.running || c.boards.every((b) => !b.enabled || b.system === "manual")}
              onClick={() => startScan(c.id)}
            >
              Scan {c.name} now
            </button>
          </section>
          <OpenRolesHistory id={c.id} version={dataVersion} />
        </div>

        <aside className="job-side">
          <section className="panel">
            <h2>My tracking</h2>
            <label className="stack">
              Status
              <select value={c.status} onChange={(e) => patch({ status: e.target.value as CompanyStatus })}>
                {(Object.keys(COMPANY_STATUS_LABEL) as CompanyStatus[]).map((s) => (
                  <option key={s} value={s}>
                    {COMPANY_STATUS_LABEL[s]}
                  </option>
                ))}
              </select>
            </label>
            {c.status === "ignored" && <p className="hint">Its jobs are hidden from the jobs list.</p>}
            <CompanySize
              company={c}
              onSave={(n) => patch({ employee_count: n })}
              onUpdated={(updated) => company.setData(updated)}
              onReload={company.reload}
            />
            <CompanyNotes company={c} onSave={(notes) => patch({ notes })} />
          </section>
        </aside>
      </div>
    </article>
  );
}

function CompanySize({
  company,
  onSave,
  onUpdated,
  onReload,
}: {
  company: Company;
  onSave: (n: number | null) => void;
  onUpdated: (c: Company) => void;
  onReload: () => void;
}) {
  const [value, setValue] = useState(company.employee_count?.toString() ?? "");
  const [lookup, setLookup] = useState<string | null>(null);
  const [looking, setLooking] = useState(false);
  const suggestion = company.size_suggestion;

  async function lookUp() {
    setLooking(true);
    try {
      setLookup((await api.lookUpSize(company.id)).result);
      onReload();
    } catch (err) {
      setLookup(err instanceof Error ? err.message : String(err));
    } finally {
      setLooking(false);
    }
  }
  async function acceptSize() {
    setLookup(null);
    try {
      onUpdated(await api.acceptSize(company.id));
    } catch (err) {
      setLookup(err instanceof Error ? err.message : String(err));
    }
  }
  useEffect(() => setValue(company.employee_count?.toString() ?? ""), [company.employee_count]);
  const parsed = value.trim() === "" ? null : Number(value.replace(/[,\s]/g, ""));
  const valid = parsed === null || (Number.isInteger(parsed) && parsed >= 0);
  const changed = parsed !== company.employee_count;

  return (
    <div className="stack">
      <label htmlFor="size">Employees</label>
      <div className="row">
        <input id="size" inputMode="numeric" value={value} placeholder="e.g. 450" onChange={(e) => setValue(e.target.value)} />
        <button type="button" className="primary" disabled={!valid || !changed} onClick={() => onSave(parsed)}>
          Save size
        </button>
      </div>
      <p className="hint">
        {SIZE_LABEL[company.size_band] ?? company.size_band}
        {company.size_source && `, ${SIZE_SOURCE_LABEL[company.size_source] ?? company.size_source}`}.
        {!valid && " Enter a whole number."}
      </p>
      {suggestion && (
        <div className="notice small">
          Wikidata may list this company as{" "}
          {suggestion.url ? (
            <a href={suggestion.url} target="_blank" rel="noreferrer">
              {suggestion.label ?? "an entry"}
            </a>
          ) : (
            suggestion.label
          )}
          {suggestion.description && ` (${suggestion.description})`} with {formatCount(suggestion.employees)} employees
          {suggestion.as_of && ` in ${suggestion.as_of}`}.{" "}
          <button type="button" className="link" onClick={acceptSize}>
            Use this size
          </button>
        </div>
      )}
      {company.size_source !== "manual" && (
        <button type="button" className="link" disabled={looking} onClick={lookUp}>
          {looking ? "Looking up…" : "Look up on Wikidata"}
        </button>
      )}
      {lookup && <p className="hint">{lookup}</p>}
    </div>
  );
}

function CompanyNotes({ company, onSave }: { company: Company; onSave: (notes: string) => void }) {
  const [text, setText] = useState(company.notes);
  useEffect(() => setText(company.notes), [company.notes]);
  return (
    <div className="stack">
      <label htmlFor="company-notes">Notes</label>
      <textarea id="company-notes" rows={4} value={text} onChange={(e) => setText(e.target.value)} />
      <div className="row">
        <button type="button" className="primary" disabled={text === company.notes} onClick={() => onSave(text)}>
          Save notes
        </button>
      </div>
    </div>
  );
}

function AddBoard({ company, systems, onAdded }: { company: Company; systems: string[]; onAdded: (c: Company) => void }) {
  const [system, setSystem] = useState("");
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(null);

  async function add(event: FormEvent) {
    event.preventDefault();
    setError(null);
    try {
      onAdded(await api.addBoard(company.id, { system, slug_or_url: value }));
      setSystem("");
      setValue("");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  return (
    <form className="add-board" onSubmit={add}>
      <div className="row">
        <select aria-label="Job system" required value={system} onChange={(e) => setSystem(e.target.value)}>
          <option value="">Add a job board…</option>
          {systems.map((s) => (
            <option key={s} value={s}>
              {SYSTEM_LABEL[s] ?? s}
            </option>
          ))}
        </select>
        {system && (
          <>
            <input
              required
              className="grow"
              aria-label="Board name or link"
              value={value}
              placeholder={system === "workday" ? "https://company.wd3.myworkdayjobs.com/Careers" : "Board name or link"}
              onChange={(e) => setValue(e.target.value)}
            />
            <button type="submit" className="primary">
              Add board
            </button>
          </>
        )}
      </div>
      {error && <p className="error" role="alert">{error}</p>}
    </form>
  );
}

/** Open Canadian roles on each day the company was scanned: is it hiring more or less? */
function OpenRolesHistory({ id, version }: { id: number; version: number }) {
  const history = useLoad(() => api.companyHistory(id), `${id}|${version}`);
  const days = history.data ?? [];
  if (days.length === 0) return null;
  const every = Math.max(1, Math.ceil(days.length / 6));
  const last = days.length - 1;
  const bars = days.map((d, i) => ({
    key: d.day,
    value: d.open,
    label: i === last || (last - i) % every === 0 ? formatDate(d.day) : "",
    tip: `${formatDate(d.day)}: ${formatCount(d.open)} open in Canada`,
  }));
  const change = days[last].open - days[0].open;
  return (
    <section className="company-history">
      <h2>Open roles over time</h2>
      {days.length < 2 ? (
        <p className="hint">
          {formatCount(days[0].open)} open in Canada at the last scan. The trend shows after scans on two different days.
        </p>
      ) : (
        <>
          <p className="hint">
            Open jobs in Canada at each day's last scan, over {days.length} days with scans:{" "}
            {change === 0 ? "no change" : `${change > 0 ? "up" : "down"} ${formatCount(Math.abs(change))}`} since{" "}
            {formatDate(days[0].day)}.
          </p>
          <BarChart bars={bars} className="company-history-chart" />
        </>
      )}
    </section>
  );
}
