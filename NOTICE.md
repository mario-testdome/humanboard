# Licences, third-party components and attribution

HumanBoard is free software under the **GNU Affero General Public License v3** ([LICENSE](LICENSE)).

HumanBoard was created by **Mario Živić** for the live broadcast of [New Zagreb Classic](https://newzgclassic.com).

## Third-party components

| Component | Use | Licence |
|---|---|---|
| **Toby 2**, "Toby © Yosha Iglesias, toby.tribychess.org" ([source](https://github.com/Yosha87/Toby)) | Human-like moves, practical chances, move distributions by rating. Run as a separate, unmodified UCI program; not included here. | AGPL v3 with additional terms (section 7): keep the attribution above wherever credits are shown; no right to use the names "Toby", "The Oracle By Yosha" or "Yosha" except for that attribution. |
| **Stockfish 19** (shipped inside the Toby package; not included here) | The lines the AI coach's facts are checked with | GPL v3 |
| **chessground** 9.2.1, Lichess ([source](https://github.com/lichess-org/chessground)) | The board (`app/web/vendor/chessground`, with its LICENSE) | GPL v3 or later |
| cburnett piece set (inside chessground's CSS), Colin M.L. Burnett | Pieces | GPL v2 or later (as listed by Lichess) |
| **chessops** 0.15.2 ([source](https://github.com/niklasf/chessops)) | Move rules in the browser (`app/web/vendor/chessops`, with its LICENSE) | GPL v3 or later |
| **@badrap/result** | Dependency of chessops (`app/web/vendor/result`, with its LICENSE) | MIT |
| **chess-openings**, Lichess ([source](https://github.com/lichess-org/chess-openings)) | Opening names for the AI coach (`app/data/openings/*.tsv`) | CC0 (public domain) |
| **python-chess** | Rules and notation on the server (installed by pip; not included) | GPL v3 or later |
| **aiohttp** and its dependencies | HTTP server and client (installed by pip; not included) | Apache 2.0 and compatible permissive licences |

The GPL v3, GPL v2-or-later, MIT and Apache 2.0 components can be combined with this AGPL v3 program. The combined
widget is distributed under the AGPL v3.

## What an operator must keep

- **Toby's attribution.** The page footer shows "Toby © Yosha Iglesias, toby.tribychess.org" with a link. Keep it
  visible, in every language.
- **Toby unmodified.** Install it with `app/tools/get_toby.py` (`deploy/docker-server.sh` does it) and do not patch it. A modified Toby offered to the
  public would have to publish its source under the AGPL, and could not be called Toby.
- **HumanBoard's source.** If you run a modified HumanBoard for others, offer them its source (AGPL section 13). Put
  your repository in `source_code` under `[website]` in `app/settings.toml`.
- **Other credits.** The footer also credits HumanBoard's author (Mario Živić · New Zagreb Classic), Stockfish, Lichess (live games) and chessground; keep those credits as
  well.

## Games and AI texts

**Games.** The app reads games live from the public Lichess broadcast API and shows them. It does not publish or
store game collections. The organizer of each broadcast decides what is broadcast and with what delay.

**Demo games.** `app/demo/nzc2026.pgn` holds eight games of New Zagreb Classic 2026, taken from its public Lichess
broadcasts and chosen by its organizing team. `app/demo/nzc2026.v2.pack.json.gz` holds their analysis by Toby
and AI coach texts about them, made by this program.

**AI coach.** The texts are written by a language model chosen by the operator (set in `app/settings.toml`).
No model or key is included. Player names are not sent to the model.
