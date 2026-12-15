import type { WorkspaceSummaryView } from "../../api/types";
import { allowed, segment, usePage, withParams, workspacesKey } from "../../api/hooks/workspace";
import { useAuth } from "../../app/providers/AuthProvider";
import { useScope } from "../../app/providers/ScopeProvider";
import { SafeLink } from "../../components/content/SafeLink";
import { KeyValue } from "../../components/data/KeyValue";
import { Pagination } from "../../components/data/Pagination";
import { Table } from "../../components/data/Table";
import { escapeText } from "../../lib/safeText";
import { QueryView } from "../workspaces/WorkspacesPage";

export default function HomePage() {
  const { me } = useAuth();
  const { scope } = useScope();
  const { query, cursor } = usePage<WorkspaceSummaryView>("/workspaces", workspacesKey);
  const projectHref = scope.projectId ? `/p/${segment(scope.projectId)}` : null;

  return <section className="section">
    <h1>Главная</h1>
    {me && <dl className="data-list">
      <KeyValue label="Пользователь" value={escapeText(me.principal.display_name)} />
      <KeyValue label="Тип" value={escapeText(me.principal.kind)} />
      <KeyValue label="Выбранная область" value={scope.projectId ? `project:${scope.projectId}` : scope.workspaceId ? `workspace:${scope.workspaceId}` : "instance"} />
    </dl>}
    <nav aria-label="Быстрые переходы">
      <ul>
        <li><SafeLink href="/inbox">Входящие</SafeLink></li>
        {projectHref && <>
          <li><SafeLink href={`${projectHref}/plans`}>Планы проекта</SafeLink></li>
          <li><SafeLink href={`${projectHref}/runs`}>Запуски проекта</SafeLink></li>
          <li><SafeLink href={`${projectHref}/files`}>Файлы проекта</SafeLink></li>
        </>}
        <li><SafeLink href="/settings">Настройки</SafeLink></li>
        <li><SafeLink href="/health">Состояние системы</SafeLink></li>
        {allowed(me, "worker.read", scope.workspaceId) && <li><SafeLink href="/workers">Воркеры</SafeLink></li>}
      </ul>
    </nav>
    <section aria-label="Рабочие пространства">
      <h2>Рабочие пространства</h2>
      <QueryView query={query}>{page => <>
        <Table rows={page.items ?? []} rowKey={row => row.workspace_id} empty="Нет рабочих пространств" columns={[
          { id: "name", header: "Название", cell: row => <SafeLink href={withParams(`/w/${segment(row.slug)}`, { workspace_id: row.workspace_id })}>{row.title}</SafeLink> },
          { id: "state", header: "Состояние", cell: row => escapeText(row.state) },
        ]} />
        <Pagination next={page.next ?? null} {...cursor} />
      </>}</QueryView>
    </section>
  </section>;
}
