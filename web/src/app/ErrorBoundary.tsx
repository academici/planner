import { Component, type PropsWithChildren } from "react";
import { ErrorPanel } from "../components/feedback/ErrorPanel";

type BoundaryState = { failed: false } | { failed: true; error: unknown };

export class ErrorBoundary extends Component<PropsWithChildren, BoundaryState> {
  override state: BoundaryState = { failed: false };

  static getDerivedStateFromError(error: unknown): BoundaryState {
    return { failed: true, error };
  }

  override render() {
    if (this.state.failed) {
      return <ErrorPanel error={this.state.error} onRetry={() => this.setState({ failed: false })} />;
    }
    return this.props.children;
  }
}
