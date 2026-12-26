import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import type { Health } from "../../api/types";
import type { FindOrphanBlobsView, PruneOrphanObjectsResult } from "../../api/types";
import type {
  DoctorResult, ListDeadOutboxResult, MigrationStatusResult, RepairStorageSafeResult,
  RetryOutboxResult, VerifyStorageResult,
} from "../../api/types";
import { allowed, operatorError, segment, sendCommand, useCursor, withParams } from "../../api/hooks/workspace";
import { useIdempotentMutation } from "../../api/idempotency";
import { HttpTransport } from "../../api/transport";
import { useAuth } from "../../app/providers/AuthProvider";
import { Pagination } from "../../components/data/Pagination";
import { Table } from "../../components/data/Table";
import { ErrorPanel } from "../../components/feedback/ErrorPanel";
import { Badge } from "../../components/primitives/Badge";
import { Button } from "../../components/primitives/Button";
import { ConfirmDialog } from "../../components/primitives/ConfirmDialog";
import { escapeText } from "../../lib/safeText";
import { QueryView } from "../workspaces/WorkspacesPage";

// Readiness is the one endpoint whose 503 JSON is a successful observation.
// Adapt only that wire response before HttpTransport's normal Problem handling.
const probes = new HttpTransport({
  getToken: () => null,
  fetch: async (path, init) => {
    const response = await fetch(path, { ...init, cache: "no-store" });
    if (path === "/health/ready" && response.status === 503 &&
        response.headers.get("content-type")?.split(";")[0] === "application/json") {
      const health = await response.clone().json().catch(() => null);
      if (health?.status === "not_ready") return Response.json(health, { headers: response.headers });
    }
    return response;
  },
});

function publicSummary(input: Health, live: boolean): Health {
  if (live && input.status === "live") return { status: "live" };
  const c = input.checks;
  if (live || !["ready", "not_ready"].includes(input.status) || !c ||
    !["ok", "fail"].includes(c.database) || !["ok", "fail"].includes(c.background) ||
    !["ok", "not_migrated", "too_new", "invalid"].includes(c.schema)) throw new Error("Некорректный ответ проверки");
  return { status: input.status, checks: { database: c.database, schema: c.schema, background: c.background } };
}

function Probe({ live }: { live: boolean }) {
  const path = live ? "/health/live" : "/health/ready";
  const query = useQuery({
    queryKey: ["health", path], refetchInterval: 15_000, retry: false,
    queryFn: async ({ signal }) => publicSummary((await probes.request<Health>("GET", path, { signal })).data, live),
  });
  return <section><h2>{live ? "Доступность" : "Готовность"}</h2>
    <QueryView query={{ data: query.data, error: operatorError(query.error) }}>{health => <>
      <Badge tone={health.status === "not_ready" ? "warning" : "success"}>{escapeText(health.status)}</Badge>
      {health.checks && <dl className="data-list">{Object.entries(health.checks).map(([key, value]) =>
        <div key={key}><dt>{escapeText(key)}</dt><dd>{escapeText(value)}</dd></div>)}</dl>}
    </>}</QueryView>
  </section>;
}

function useHealthRead<T>(path: string, group = path) {
  const { transport } = useAuth();
  const query = useQuery({
    queryKey: ["health", group, path], refetchInterval: 15_000, retry: false,
    queryFn: async ({ signal }) => (await transport.request<T>("GET", path, { signal })).data,
  });
  return { data: query.data, error: operatorError(query.error) };
}

function Checks({ path }: { path: string }) {
  const query = useHealthRead<DoctorResult>(path);
  return <QueryView query={query}>{view => <Table rows={view.checks} rowKey={r => r.id} empty="Нет проверок" columns={[
    { id: "id", header: "Проверка", cell: r => escapeText(r.id) },
    { id: "status", header: "Статус", cell: r => escapeText(r.status) },
    { id: "message", header: "Результат", cell: r => escapeText(r.message) },
    { id: "hint", header: "Подсказка", cell: r => r.hint && escapeText(r.hint) },
  ]} />}</QueryView>;
}

function Diagnostics() {
  const [only, setOnly] = useState("");
  return <section><h2>Подробное состояние</h2><Checks path="/health/details" />
    <h2>Doctor</h2>
    <form onSubmit={e => {
      e.preventDefault();
      setOnly(String(new FormData(e.currentTarget).get("only")).split(/[,\s]+/u).filter(Boolean).join(","));
    }}>
      <label>Коды проверок через запятую<input name="only" /></label>
      <Button type="submit">Применить фильтр</Button>
    </form>
    <Checks path={withParams("/api/v1/doctor", { only })} />
  </section>;
}

function Migrations() {
  const query = useHealthRead<MigrationStatusResult>("/api/v1/admin/migrations");
  return <section><h2>Миграции</h2><QueryView query={query}>{view => <>
    <p>{escapeText(view.state)} · Версия БД {view.db_version} · Версия приложения {view.known_version}</p>
    <Table rows={view.migrations} rowKey={r => r.version} empty="Нет миграций" columns={[
      { id: "version", header: "Версия", cell: r => r.version },
      { id: "name", header: "Название", cell: r => escapeText(r.name) },
      { id: "state", header: "Состояние", cell: r => escapeText(r.state) },
    ]} />
  </>}</QueryView></section>;
}

function Outbox() {
  const { transport } = useAuth();
  const client = useQueryClient();
  const cursor = useCursor("/api/v1/admin/outbox/dead");
  const query = useHealthRead<ListDeadOutboxResult>(cursor.path, "outbox");
  const retry = useIdempotentMutation(async (id: string, key) => {
    const result = await sendCommand<RetryOutboxResult>(transport, { path: `/admin/outbox/${segment(id)}/retry` }, key);
    await client.invalidateQueries({ queryKey: ["health", "outbox"] });
    return result.data;
  });
  return <section><h2>Недоставленные события</h2>
    <QueryView query={query}>{view => <>
      <Table rows={view.items} rowKey={r => r.outbox_id} empty="Нет недоставленных событий" columns={[
        { id: "event", header: "Событие", cell: r => escapeText(r.event_id) },
        { id: "destination", header: "Назначение", cell: r => escapeText(r.destination) },
        { id: "attempts", header: "Попытки", cell: r => r.attempts },
        { id: "retry", header: "Действие", cell: r => <Button disabled={retry.status === "pending"} onClick={() => retry.submit(r.outbox_id)}>Повторить доставку</Button> },
      ]} /><Pagination {...cursor} next={view.next} />
    </>}</QueryView>
    {retry.error && <ErrorPanel error={operatorError(retry.error)} onRetry={retry.retry} />}
    {retry.data && <p role="status">Возвращено в очередь · {retry.data.requeued}</p>}
  </section>;
}

function StorageIntegrity() {
  const { transport } = useAuth();
  const [verifyReport, setVerifyReport] = useState<VerifyStorageResult>();
  const [verifyError, setVerifyError] = useState<unknown>();
  const [verifying, setVerifying] = useState(false);
  const [repairResult, setRepairResult] = useState<RepairStorageSafeResult>();
  const [orphans, setOrphans] = useState<FindOrphanBlobsView>();
  const [orphansError, setOrphansError] = useState<unknown>();
  const [findingOrphans, setFindingOrphans] = useState(false);
  const [confirmPrune, setConfirmPrune] = useState(false);
  const [pruneResult, setPruneResult] = useState<PruneOrphanObjectsResult>();

  const repair = useIdempotentMutation(async (_: void, key) => {
    const result = await sendCommand<RepairStorageSafeResult>(transport, { path: "/admin/storage/repair" }, key);
    setRepairResult(result.data);
    return result.data;
  });

  const prune = useIdempotentMutation(async (reportDigest: string, key) => {
    const result = await sendCommand<PruneOrphanObjectsResult>(
      transport,
      {
        path: "/admin/orphan-blobs/prune",
        body: { report_digest: reportDigest, confirm: true },
      },
      key,
    );
    setPruneResult(result.data);
    return result.data;
  });

  async function verify() {
    if (verifying) return;
    setVerifying(true);
    setVerifyError(undefined);
    try {
      const { data } = await transport.request<VerifyStorageResult>("GET", "/api/v1/admin/storage/verify");
      setVerifyReport(data);
    } catch (error) {
      setVerifyError(operatorError(error));
    } finally {
      setVerifying(false);
    }
  }

  async function findOrphans() {
    if (findingOrphans) return;
    setFindingOrphans(true);
    setOrphansError(undefined);
    try {
      const { data } = await transport.request<FindOrphanBlobsView>("GET", "/api/v1/admin/orphan-blobs");
      setOrphans(data);
    } catch (error) {
      setOrphansError(operatorError(error));
    } finally {
      setFindingOrphans(false);
    }
  }

  return <section>
    <h2>Целостность хранилища</h2>
    <div className="toolbar">
      <Button disabled={verifying} onClick={() => void verify()}>Проверить хранилище</Button>
      <Button disabled={repair.status === "pending"} onClick={() => repair.submit(undefined)}>Исправить безопасные</Button>
      <Button disabled={findingOrphans} onClick={() => void findOrphans()}>Найти осиротевшие блобы</Button>
      <Button disabled={!orphans || !orphans.orphan_objects.length || prune.status === "pending"}
        onClick={() => setConfirmPrune(true)}>Удалить осиротевшие блобы</Button>
    </div>
    <ConfirmDialog
      open={confirmPrune}
      destructive
      title="Удалить осиротевшие блобы?"
      {...(orphans ? { description: `Будет удалено объектов: ${orphans.orphan_objects.length}. Действие необратимо.` } : {})}
      confirmLabel="Удалить"
      onClose={() => setConfirmPrune(false)}
      onConfirm={() => {
        if (orphans) prune.submit(orphans.report_digest);
        setConfirmPrune(false);
      }}
    />
    {verifyError != null && <ErrorPanel error={verifyError} />}
    {repair.error && <ErrorPanel error={operatorError(repair.error)} onRetry={repair.retry} />}
    {verifyReport && <>
      <p>Ошибки: {verifyReport.counts.error} · Предупреждения: {verifyReport.counts.warning} · Инфо: {verifyReport.counts.info}</p>
      <Table rows={verifyReport.findings} rowKey={(r) => `${r.code}:${r.target.id}`} empty="Нарушений не найдено" columns={[
        { id: "code", header: "Код", cell: (r) => escapeText(r.code) },
        { id: "severity", header: "Важность", cell: (r) => escapeText(r.severity) },
        { id: "detail", header: "Описание", cell: (r) => escapeText(r.detail) },
      ]} />
    </>}
    {repairResult && <p role="status">Исправлено записей · {repairResult.repaired.length} (пропущено · {repairResult.skipped.length})</p>}
    {orphansError != null && <ErrorPanel error={orphansError} />}
    {prune.error && <ErrorPanel error={operatorError(prune.error)} onRetry={prune.retry} />}
    {orphans && <p>Осиротевших объектов: {orphans.orphan_objects.length} · Отсутствующих: {orphans.missing_objects.length}</p>}
    {pruneResult && <p role="status">Удалено объектов · {pruneResult.deleted}</p>}
  </section>;
}

export default function HealthPage() {
  const { me } = useAuth();
  return <section><h1>Состояние системы</h1>
    <Probe live /><Probe live={false} />
    {allowed(me, "config.read") && <Diagnostics />}
    {/* The degraded route has a bearer token and the server checks admin.storage. */}
    {(!me || allowed(me, "admin.storage")) && <Migrations />}
    {allowed(me, "admin.storage") && <StorageIntegrity />}
    {allowed(me, "admin.events") && <Outbox />}
  </section>;
}
