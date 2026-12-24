"""Aide de test : invite un membre puis accepte l'invitation."""
import re


def add_member(self, email, password="AgentPass123", name="Agent Un", role="agent"):
    resp = self.post("/admin/utilisateurs/nouveau", {"email": email, "role": role})
    sent = self.query_one("SELECT body FROM email_outbox WHERE to_email = ? ORDER BY id DESC", (email,))
    if not sent:
        return resp
    path = re.search(r"/invitation/[\w-]+", sent["body"]).group(0)
    guest = self.app.test_client()
    guest.get(path)
    with guest.session_transaction() as sess:
        sess["_csrf"] = "jeton-invite"
    guest.post(path, data={"csrf_token": "jeton-invite", "name": name,
                           "password": password, "confirm_password": password})
    return resp
