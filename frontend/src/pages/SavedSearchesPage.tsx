import { useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { LEVEL_LABEL, YEARS_LABEL } from "../format";
import { setStartSearch, startSearch } from "../params";
import { useLoad } from "../state";
import type { SavedSearch } from "../types";

const FILTER_LABEL: Record<string, string> = {
  title_only: "titles only",
  provinces: "where",
  sizes: "size",
  status: "status",
  posted_within: "posted within (days)",
  posted_before: "posted more than (days) ago",
  workplaces: "workplace",
  systems: "job system",
  has_salary: "salary listed",
  include_closed: "closed included",
  include_ignored: "ignored companies included",
  company: "company",
  sort: "sorted by",
  roles: "role",
  all_roles: "all roles",
  levels: "experience level",
  years: "years asked",
};

// Filters whose values read better in words ("entry,mid" → "Entry, Mid").
const VALUE_LABEL: Record<string, Record<string, string>> = { levels: LEVEL_LABEL, years: YEARS_LABEL };

function describeValue(key: string, value: string): string {
  const labels = VALUE_LABEL[key];
  return labels ? value.split(",").map((v) => labels[v.trim()] ?? v.trim()).join(", ") : value;
}

function describe(search: SavedSearch): string {
  const parts = Object.entries(search.filters)
    .filter(([key]) => key !== "q" && key !== "order" && key !== "new_since")
    .map(([key, value]) =>
      value === "1" ? FILTER_LABEL[key] ?? key : `${FILTER_LABEL[key] ?? key}: ${describeValue(key, value)}`,
    );
  return parts.length ? parts.join("; ") : "No other filters";
}

export default function SavedSearchesPage() {
  const searches = useLoad(() => api.savedSearches(), "all");
  const [start, setStart] = useState(startSearch);
  const [error, setError] = useState<string | null>(null);

  function toggleStart(query: string) {
    const next = start === query ? null : query;
    setStartSearch(next);
    setStart(next);
  }

  async function toggleSources(search: SavedSearch) {
    setError(null);
    try {
      const updated = await api.patchSavedSearch(search.id, { use_for_sources: !search.use_for_sources });
      searches.setData((list) => list?.map((s) => (s.id === updated.id ? updated : s)));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  async function remove(search: SavedSearch) {
    if (!window.confirm(`Delete the saved search "${search.name}"?`)) return;
    setError(null);
    try {
      await api.deleteSavedSearch(search.id);
      searches.setData((list) => list?.filter((s) => s.id !== search.id));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }

  return (
    <div className="narrow">
      <h1>Saved searches</h1>
      <p className="lead">
        Save a search from the jobs list to come back to it in one click. Pick one to open the Jobs page with,
        such as the roles, places and levels you're applying for; Clear all on the Jobs page still shows everything. Searches you mark for big job boards are
        also what large Workday sites (TD, RBC, BMO, CIBC) get searched for during a scan, since those sites have
        too many jobs to read in full.
      </p>
      {searches.error && <p className="error" role="alert">{searches.error}</p>}
      {error && <p className="error" role="alert">{error}</p>}
      {searches.data && searches.data.length === 0 && (
        <p className="empty">
          No saved searches yet. Search for something on the <Link to="/">jobs list</Link>, then choose Save search.
        </p>
      )}
      <ul className="saved-list">
        {searches.data?.map((s) => {
          const query = new URLSearchParams(s.filters);
          if (s.query && !query.has("q")) query.set("q", s.query);
          return (
            <li key={s.id} className="panel">
              <div className="saved-head">
                <Link to={`/?${query}`} className="job-title">
                  {s.name}
                </Link>
                <button type="button" className="link danger" onClick={() => remove(s)}>
                  Delete
                </button>
              </div>
              <p>{s.query ? <q>{s.query}</q> : <span className="hint">No keywords</span>}</p>
              <p className="hint">{describe(s)}</p>
              <label className="check">
                <input
                  type="checkbox"
                  checked={start === query.toString()}
                  onChange={() => toggleStart(query.toString())}
                />
                Open the Jobs page with this search
              </label>
              <label className="check">
                <input type="checkbox" checked={s.use_for_sources} onChange={() => toggleSources(s)} />
                Use these keywords when scanning big job boards
              </label>
            </li>
          );
        })}
      </ul>
    </div>
  );
}
