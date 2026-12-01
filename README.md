# tesco-ie-mcp

An MCP server for **Tesco Ireland (tesco.ie)**. It works with any MCP client and lets it shop with your own Tesco account: search products, read their labels (cooking instructions, ingredients, nutrition), read and change your real trolley, go through your favourites and past orders, and check or book delivery slots. In clients that support MCP Apps it can also show your trolley and search results as interactive cards, with photos, offers and − / + buttons.

> **Unofficial.** This project has no connection to Tesco. It uses the same private web API that tesco.ie uses in your browser. That API can change at any time, and automated access may go against Tesco's terms of use. You use it with your own account and at your own risk.

## What it can do

| Tool | What it does |
| --- | --- |
| `tesco_status` | Checks whether the sign-in works and until when |
| `tesco_troubleshoot` | Explains an error code another tool returned: what happened, what the assistant may do, what you can do |
| `search_products` | Searches tesco.ie, several queries in one request; returns prices, unit prices and Clubcard offers |
| `get_product` | Full label details for one or more products: cooking and heating instructions, storage and freezing, ingredients (allergens in bold), nutrition, pack size, origin, warnings |
| `get_basket` | Reads your real trolley: lines, Tesco's guide price, savings, how far you are from the €45 minimum, booked slot, and each multi-buy offer in it with how many more items it needs |
| `get_offer_products` | Every product in one offer (the list you see when you tap an offer in the app), by the offer id the other tools return |
| `update_basket` | Sets quantities (0 removes) and returns only the changed lines and new totals; refuses while an order is being amended |
| `get_favourites` | All of your favourites, every page; compact by default |
| `get_orders` / `get_order_items` | Past and upcoming orders with their real order numbers, and what was in each |
| `get_delivery_slots` / `book_delivery_slot` | Available home-delivery slots in Dublin time; reserves or releases a slot |
| `show_basket` / `show_products` / `show_offer` | The interactive trolley card, and product-picker cards for search results, chosen product ids or one offer |

It never places or pays for an order. Checkout always stays with you on tesco.ie.

## Requirements

- [uv](https://docs.astral.sh/uv/). It installs Python dependencies automatically from the header of each script.
- Google Chrome, which is only used for the one-time sign-in.
- A tesco.ie account.

## 1. Sign in once

```sh
uv run login.py
```

A separate Chrome window opens on the tesco.ie sign-in page. It uses its own profile, not your everyday Chrome. Sign in, tick **Keep me signed in**, and the window closes by itself.

The session is saved in `~/.config/tesco-mcp/` (`%USERPROFILE%\.config\tesco-mcp\` on Windows), outside the project folder. After that the server renews its own access token over plain HTTP, with no browser. How long a sign-in lasts is up to Tesco (a similar project reports about 30 days; not measured here yet). When it runs out, the tools return `SIGN_IN_EXPIRED`, and you run `login.py` again.

## 2. Connect it to your MCP client

### Local

The server runs on your computer and talks to the client over stdio. Any MCP client that can launch a local server can use this command:

```sh
uv run --script /full/path/to/tesco_server.py --stdio
```

Taking Claude as an example, for Claude Desktop add this to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "tesco": {
      "command": "uv",
      "args": ["run", "--script", "/full/path/to/tesco_server.py", "--stdio"]
    }
  }
}
```

For Claude Code:

```sh
claude mcp add tesco -- uv run --script /full/path/to/tesco_server.py --stdio
```

### Remote (to use it from your phone too)

Run the server in HTTP mode on an always-on computer:

```sh
uv run tesco_server.py          # Streamable HTTP on 127.0.0.1:8789, endpoint /mcp
```

Next, expose it over HTTPS with a tunnel such as Tailscale Funnel or Cloudflare Tunnel, behind a **long, random path prefix**. For example, map `https://your-host/<random-secret>` to `http://127.0.0.1:8789`. Then add `https://your-host/<random-secret>/mcp` to any MCP client that supports remote servers (Streamable HTTP). Taking Claude as an example, add it as a custom connector.

**Anyone who has that URL can change your trolley.** Keep it secret, and never commit it.

To have card photos load through your server instead of straight from Tesco's image CDN, set the full public base URL, including the secret prefix. You can set it as an environment variable:

```sh
TESCO_PUBLIC_URL=https://your-host/<random-secret>
```

Or put it in `~/.config/tesco-mcp/config.json`:

```json
{ "TESCO_PUBLIC_URL": "https://your-host/<random-secret>" }
```

`PORT` changes the local port (default `8789`).

## Cards

`show_basket` and `show_products` return [MCP Apps](https://github.com/modelcontextprotocol/ext-apps) cards:

- **Trolley card:** every line with its photo, offers, − / + buttons, and remove with undo. It also shows Tesco's guide price and how far you are from the minimum.
- **Product picker:** search results with an **Add** button, which turns into a quantity stepper once the product is in your trolley.

The buttons change your real trolley straight away. In clients that don't render MCP Apps, the same tools still return the data as JSON.

## Notes on tesco.ie

These details were tested against a real tesco.ie account and differ from the UK site:

- Plain-HTTP token renewal works on tesco.ie, so a browser is only needed for the first sign-in.
- Tesco's `afterDiscount` promotion field holds the regular price on tesco.ie. The single-item Clubcard price is read from the offer text instead, for example "€2.25 Save 25% Clubcard Price". Multi-buys and meal deals are not treated as item prices.
- Orders are listed by the order number you see in Tesco's emails (`1234-5678-901`), not by the internal id.
- Favourites are read across every page (up to 100 per page).
- Delivery slots get short names in Dublin time (`YYYY-MM-DD HH:MM`) instead of Tesco's long ids.

## Credits

- [GavinAttard/tesco-grocery-mcp](https://github.com/GavinAttard/tesco-grocery-mcp), the Tesco UK MCP server. The shape of the GraphQL queries follows it.
- [tobyandrews1985/basketeer](https://github.com/tobyandrews1985/basketeer), which first worked out Tesco's refresh-token URL and the roughly 30-day session.

Both are MIT-licensed. This project is a separate Python implementation.

## License

[MIT](LICENSE)
