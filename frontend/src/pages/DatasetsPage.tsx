import { Link, useNavigate } from "react-router";

import { listDatasets } from "../api/endpoints";
import { EmptyState, ErrorMessage, Loading } from "../components/feedback";
import { UploadPanel } from "../components/UploadPanel";
import { useAsync } from "../hooks/useAsync";
import { formatDateTime } from "../utils/format";

export function DatasetsPage() {
  const navigate = useNavigate();
  const { data, error, loading, reload } = useAsync(() => listDatasets(), []);

  return (
    <div className="page">
      <div className="page-header">
        <div>
          <h1>Datasets</h1>
          <p className="muted">
            Upload data, then ask questions about it. Every answer is computed from your data.
          </p>
        </div>
      </div>
      <div className="grid-2">
        <section aria-labelledby="your-datasets">
          <h2 id="your-datasets">Your datasets</h2>
          {loading && <Loading />}
          {error !== null && <ErrorMessage error={error} onRetry={reload} />}
          {data && data.items.length === 0 && (
            <EmptyState title="No datasets yet">
              Upload a CSV or Excel file to get started.
            </EmptyState>
          )}
          {data && data.items.length > 0 && (
            <div className="table-wrap">
              <table className="list-table">
                <thead>
                  <tr>
                    <th scope="col">Name</th>
                    <th scope="col" className="num">
                      Rows
                    </th>
                    <th scope="col" className="num">
                      Columns
                    </th>
                    <th scope="col" className="num">
                      Versions
                    </th>
                    <th scope="col">Updated</th>
                  </tr>
                </thead>
                <tbody>
                  {data.items.map((dataset) => (
                    <tr key={dataset.id}>
                      <td>
                        <Link to={`/datasets/${dataset.id}`}>{dataset.name}</Link>
                        {dataset.description && (
                          <div className="muted small">{dataset.description}</div>
                        )}
                      </td>
                      <td className="num">
                        {dataset.latest_version?.row_count.toLocaleString() ?? "–"}
                      </td>
                      <td className="num">{dataset.latest_version?.column_count ?? "–"}</td>
                      <td className="num">{dataset.version_count}</td>
                      <td>{formatDateTime(dataset.updated_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {data.total > data.items.length && (
                <p className="muted small">
                  Showing {data.items.length} of {data.total} datasets.
                </p>
              )}
            </div>
          )}
        </section>
        <UploadPanel onUploaded={(response) => navigate(`/datasets/${response.dataset.id}`)} />
      </div>
    </div>
  );
}
