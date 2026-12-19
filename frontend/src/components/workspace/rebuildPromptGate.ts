/** One confirmation per workspace context; old confirmations cannot execute. */
export function createRebuildPromptGate() {
  let epoch = 0;
  let active: { epoch: number; context: string } | null = null;
  return {
    begin(context: string) {
      if (active) return null;
      active = { epoch: ++epoch, context };
      return active;
    },
    isCurrent(ticket: { epoch: number; context: string }, context: string) {
      return active === ticket && ticket.epoch === epoch && ticket.context === context;
    },
    invalidate() {
      epoch += 1;
      active = null;
    },
  };
}
