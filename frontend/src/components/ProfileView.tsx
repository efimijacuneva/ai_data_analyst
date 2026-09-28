import type { DatasetVersionDetail } from "../api/types";
import { formatBytes, formatDateTime, formatPercent, formatValue, humanize } from "../utils/format";
import { Notice } from "./feedback";

export function ProfileView({ version }: { version: DatasetVersionDetail }) {
  const profile = version.profile;
  return (
    <section aria-labelledby="profile-heading" className="card">
      <h2 id="profile-heading">
        Version {version.version_number} · {version.original_filename}
      </h2>
      <dl className="facts">
        <div>
          <dt>Rows</dt>
          <dd>{version.row_count.toLocaleString()}</dd>
        </div>
        <div>
          <dt>Columns</dt>
          <dd>{version.column_count}</dd>
        </div>
        <div>
          <dt>Size</dt>
          <dd>{formatBytes(version.size_bytes)}</dd>
        </div>
        <div>
          <dt>Uploaded</dt>
          <dd>{formatDateTime(version.created_at)}</dd>
        </div>
        {profile && (
          <div>
            <dt>Duplicate rows</dt>
            <dd>{profile.duplicate_row_count ?? "–"}</dd>
          </div>
        )}
      </dl>
      {version.profiling_status === "pending" && (
        <Notice>The profile is still being computed.</Notice>
      )}
      {version.profiling_status === "failed" && (
        <Notice kind="warning">
          {version.profiling_error ?? "Profiling failed for this version."}
        </Notice>
      )}
      {profile && (
        <>
          {profile.warnings.length > 0 && (
            <Notice kind="warning">
              <ul>
                {profile.warnings.map((warning) => (
                  <li key={warning}>{warning}</li>
                ))}
              </ul>
            </Notice>
          )}
          {profile.sampled && (
            <p className="muted small">
              Distribution statistics were computed on a random sample of{" "}
              {profile.sample_size.toLocaleString()} rows.
            </p>
          )}
          <div className="table-wrap">
            <table className="data-table profile-table">
              <caption>Column profile</caption>
              <thead>
                <tr>
                  <th scope="col">Column</th>
                  <th scope="col">Type</th>
                  <th scope="col" className="num">
                    Missing
                  </th>
                  <th scope="col" className="num">
                    Unique
                  </th>
                  <th scope="col">Summary</th>
                </tr>
              </thead>
              <tbody>
                {profile.columns.map((column) => (
                  <tr key={column.name}>
                    <th scope="row">
                      {column.name}
                      {column.is_likely_id && <span className="tag">id</span>}
                      {column.is_potential_target && (
                        <span className="tag" title={column.target_reason ?? undefined}>
                          target?
                        </span>
                      )}
                    </th>
                    <td>
                      {humanize(column.semantic_type)}{" "}
                      <span className="muted small">({column.dtype})</span>
                    </td>
                    <td className="num">{formatPercent(column.missing_pct)}</td>
                    <td className="num">{column.unique_count.toLocaleString()}</td>
                    <td className="small">
                      {column.numeric
                        ? `min ${formatValue(column.numeric.min)} · mean ${formatValue(column.numeric.mean)} · max ${formatValue(column.numeric.max)}`
                        : column.datetime
                          ? `${column.datetime.min ?? "–"} → ${column.datetime.max ?? "–"}`
                          : column.top_values
                            ? column.top_values
                                .slice(0, 3)
                                .map((item) => `${item.value} (${item.count})`)
                                .join(", ")
                            : column.sample_values.slice(0, 3).join(", ")}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </section>
  );
}
