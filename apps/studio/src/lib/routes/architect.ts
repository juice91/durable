/** `/architect?workflow=<id>`: the page with that workflow open in its Workflow tab. */
export const ARCHITECT_WORKFLOW_PARAM = "workflow";

export const architectRoutes = {
  /** `/architect`: describe an agent, fill in the form, save and go live. */
  architect: (): string => "/architect",
  /** `/architect` editing one workflow (row id or slug). */
  architectWorkflow: (workflowId: string): string => `/architect?${ARCHITECT_WORKFLOW_PARAM}=${encodeURIComponent(workflowId)}`,
};
