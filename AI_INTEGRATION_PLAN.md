# Genie AI capabilities

Genie lives inside the existing Flask customer workspace and uses the existing Firestore catalogue, account preferences, order history, cart, and order workflows. Gemini is called only by the Flask server using `GEMINI_API_KEY` and `GEMINI_MODEL`. Model output is treated as intent and explanatory text; Flask verifies dishes, availability, prices, cart ownership, order ownership, and action eligibility.

## Implemented in this app

- Conversational catalogue search, clarification, persistent multi-turn chats, and add/remove/replace/quantity actions against the existing single-restaurant session cart.
- Personalized recommendations from saved restaurant favorites and previous order items, with saved diet, allergen, and dish-budget filters.
- Mood and meal-time recommendations; a weather shortcut that asks for browser location only after the user selects it, fetches current conditions from Open-Meteo, and does not persist coordinates.
- Voice input and spoken replies using browser speech APIs. English, Hindi, Telugu, and Hinglish are available as saved reply-language preferences; browser speech support varies.
- Food-photo search using Gemini image understanding. Images are validated, size-limited, sent to Gemini for dish/cuisine terms, then matched against available catalogue items. The image itself is not saved.
- Budget combo suggestions from one restaurant, with server-side validation before adding a combo to the bag.
- Customer order status/tracking answers and a confirmation-gated cancellation for eligible development mock orders.
- Summaries of stored customer reviews and admin-only AI summaries of capped business metrics.

## Guardrails and limitations

- A Genie cart action only edits the current bag. Checkout remains a separate user-confirmed workflow and real payment remains unconfigured.
- A placed order cannot be edited after restaurant acceptance; Genie can explain its status and offer the existing cancellation path while the order is eligible.
- Dietary and allergen filters depend on restaurant menu metadata. Unknown allergen metadata is excluded when an allergen restriction is active; these fields are not a medical safety guarantee.
- Recommendation relevance depends on the quantity and quality of menu, favorite, and order-history data. Review summaries use stored reviews only. Admin insight inputs are capped samples, not audited accounting.
- Weather uses Open-Meteo current conditions after an explicit location action. Browser geolocation and speech APIs require browser support and appropriate permissions.
- If Gemini is unavailable, deterministic catalogue matching and browser features remain available, with reduced language understanding and generated summaries.
