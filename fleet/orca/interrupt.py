from fleet.orca.advisor import mail_message
from fleet.orca.failure import OrcaError

ACCEPTED = ("stop requested", "stopped current turn")


def interrupt_turn(orca, dispatch, terminal, body):
    receipt = orca.call("orchestration", "send", "--to", f"dispatch:{dispatch}", "--interrupt", "--type", "handoff",
                        "--subject", "Tool deadline exceeded", "--body", body, operation=f"interrupt {terminal}", run_host=True)
    if not isinstance(receipt, dict) or receipt.get("interrupt") not in ACCEPTED:
        raise OrcaError(f"Orca did not accept the interrupt for {terminal}")
    return mail_message(receipt, terminal)
