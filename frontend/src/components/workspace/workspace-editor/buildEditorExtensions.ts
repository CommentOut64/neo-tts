import { PauseBoundary } from "./pauseBoundary";
import { SegmentAnchorMark } from "./segmentAnchorMark";
import {
  CompositionSandboxExtension,
  type PauseBoundaryViewContext,
} from "./compositionSandboxPlugin";

export interface WorkspaceEditorExtensionOptions {
  onActivateEdge: (edgeId: string | null) => void;
  getOrderedSegmentIds: () => readonly string[];
  edgeViewState?: PauseBoundaryViewContext;
  onRejectedTopologyEdit?: () => void;
}

export function buildEditorExtensions(
  options: WorkspaceEditorExtensionOptions,
) {
  return [
    SegmentAnchorMark,
    PauseBoundary.configure({
      onActivateEdge: options.onActivateEdge,
      edgeViewState: options.edgeViewState,
    }),
    CompositionSandboxExtension.configure({
      getOrderedSegmentIds: options.getOrderedSegmentIds,
      onRejectedTopologyEdit: options.onRejectedTopologyEdit,
    }),
  ];
}
