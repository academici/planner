import type { ReactNode } from "react";
import { Skeleton } from "../primitives/Skeleton";
import { ErrorPanel } from "./ErrorPanel";

export function QueryView<T>({ query, children }: {
  query: { data: T | undefined; error: unknown; refetch?: () => unknown };
  children(data: T): ReactNode;
}) {
  if (query.error) {
    return <ErrorPanel error={query.error} {...(query.refetch ? { onRetry: () => { void query.refetch?.(); } } : {})} />;
  }
  if (query.data === undefined) return <Skeleton />;
  return <>{children(query.data)}</>;
}
