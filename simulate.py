"""Interactive CLI simulator to test the WhatsApp lead-intake bot locally."""

from __future__ import annotations

from dotenv import load_dotenv

from bot import IntakeBot
from store import Store


def main() -> None:
    load_dotenv()
    store = Store("data/test_bot.sqlite3")
    bot = IntakeBot(store=store, leads_dir="leads")

    wa_id = "sim-919876543210"
    profile_name = "Rahul"
    print("WhatsApp Lead Bot Simulator (type 'exit' to quit, 'reset' to start over)\n")

    while True:
        try:
            user_msg = input("Client> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye!")
            break
        if not user_msg:
            continue
        if user_msg.lower() == "exit":
            break

        result = bot.handle_message(wa_id=wa_id, user_text=user_msg, profile_name=profile_name)
        print(f"\nBot> {result['reply']}\n")
        if result.get("lead_submitted"):
            destinations = []
            if result.get("sheet_sent"):
                destinations.append("sent to Google Sheet")
            if result.get("email_sent"):
                destinations.append("emailed")
            if not destinations:
                destinations.append("saved locally in ./leads/")
            print(f"[Lead #{result.get('lead_id')} captured — {', '.join(destinations)}]\n")


if __name__ == "__main__":
    main()
