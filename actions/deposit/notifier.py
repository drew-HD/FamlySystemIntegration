"""Posts the deposit messages through integrations.slack (same channel as onboarding). Never raises. The worker
takes any object with these methods, so tests pass a fake."""

from integrations import slack
from integrations.deal_owner import with_owner

from . import approval


class SlackNotifier:
    def gate(self, text: str, job_id: str, nonce: str, deal_id=None) -> str | None:
        return slack.post_deposit_gate(with_owner(text, deal_id), approval.button_value(job_id, nonce))

    def hold_notice(self, text: str, job_id: str, nonce: str, deal_id=None) -> bool:
        """A hold notice with a Retry button."""
        return slack.post_deposit_hold(with_owner(text, deal_id), approval.button_value(job_id, nonce)) is not None

    def notice(self, text: str, deal_id=None) -> bool:
        return slack.post_notice(with_owner(text, deal_id))
