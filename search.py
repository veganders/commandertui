"""Card search screen."""

from __future__ import annotations

from typing import Callable, Optional

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Input, Label, ListItem, ListView

from rich.text import Text
from db import And, Atom, Card, CardDB, _parse_colon_atom, parse_query, validate_query
from models import MAYBEBOARD, CardEntry, CardRole, Deck, Group
from partner import partner_mode, partner_filter
from settings import Settings
from widgets import CardDetail, ColorChoiceModal, FilterSuggestions, QueryInput

MODE_COMMANDER = "commander"
MODE_PARTNER = "partner"
MODE_GROUP = "group"

def route_groups(card: Card, deck: Deck, db: CardDB) -> list[Group]:
    """Return groups the card should be placed in according to active routing rules.

    Rules come from db.settings.routes (global) and deck.local_routes (local).
    Missing groups are created in deck on the fly.
    """
    rules = [r for r in db.settings.routes if r.enabled]
    rules += [r for r in deck.local_routes if r.enabled]

    name_map = {g.name.lower(): g for g in deck.groups}
    targets: list[Group] = []

    for rule in rules:
        try:
            node = parse_query(rule.query)
        except Exception:
            continue
        if not db.matches(card, node):
            continue
        gname_lower = rule.group.lower()
        if gname_lower not in name_map:
            new_group = Group(name=rule.group)
            deck.groups.append(new_group)
            name_map[gname_lower] = new_group
        g = name_map[gname_lower]
        if g not in targets:
            targets.append(g)

    return targets


def apply_routing_rules(deck: Deck, db: CardDB) -> None:
    """Retroactively apply all active routing rules to every card in deck.

    Only adds memberships — never removes existing ones.
    """
    all_entries = list(deck.entries.values())
    for role_entry in (deck.commander, deck.partner):
        if role_entry:
            all_entries.append(role_entry)
    for entry in all_entries:
        for group in route_groups(entry.card, deck, db):
            entry.join_group(group.name)


class CardListScreen(Screen):
    """Base screen: a scrollable card list on the left, CardDetail panel on the right.

    Subclasses override _compose_header() to yield their title bar / search bar,
    then populate self._results with the cards to display.

    Hook methods to override in subclasses:
      _compose_header()        — widgets above the list+detail split (default: none)
      _run_search(query)       — called when the search input settles; default is a no-op
      _card_count(card)        — copies currently "active" (drives the [+]/[N] prefix)
      _card_extra_prefix(card) — optional Text before the card label (e.g. a score)

    Subclasses that add a search bar should set self._suggestions to a FilterSuggestions
    instance in their __init__; the base event handlers (on_input_changed,
    on_query_input_debounced, on_list_view_selected, on_key) all delegate to it
    automatically when it is not None.
    """

    _LIST_ID = "card-list"

    BINDINGS = [
        Binding("space", "toggle_card", "Add/Remove"),
        Binding("m", "toggle_maybeboard", "Maybeboard"),
        Binding("+", "increment_card", "+1"),
        Binding("-", "decrement_card", "-1"),
    ]

    CSS = """
    #cl-bottom { height: 1fr; }
    #card-list { width: 1fr; border-right: solid $primary; }
    CardDetail { width: 1fr; padding: 1 2; }
    """

    def __init__(self, db: CardDB, deck: Deck, settings: Settings) -> None:
        super().__init__()
        self._db = db
        self._deck = deck
        self._settings = settings
        self._results: list[Card] = []
        self._current_card: Optional[Card] = None
        self._suggestions: Optional[FilterSuggestions] = None

    # ── layout ─────────────────────────────────────────────────────────────────

    def _compose_header(self) -> ComposeResult:
        """Yield widgets that appear above the list+detail split (e.g. a search bar).
        Default: nothing. Override in subclasses."""
        yield from ()

    def compose(self) -> ComposeResult:
        yield from self._compose_header()
        with Horizontal(id="cl-bottom"):
            yield DataTable(id="card-list", cursor_type="row", show_header=False)
            yield CardDetail()
        yield Footer()

    # ── helpers ────────────────────────────────────────────────────────────────

    def _deck_color_identity(self) -> set[str]:
        """Union of commander + partner color identities; empty set if no commander."""
        ci: set[str] = set()
        if self._deck.commander:
            ci.update(self._deck.commander.color_identity)
        if self._deck.partner:
            ci.update(self._deck.partner.color_identity)
        return ci

    # ── hooks ──────────────────────────────────────────────────────────────────

    def _run_search(self, query: str) -> None:
        """Called when the search input settles. Override in subclasses."""
        pass

    def _card_count(self, card: Card) -> int:
        """How many copies of card are currently in the deck (drives [+]/[N] prefix)."""
        return self._deck.count_of(card.oracle_id)

    def _card_extra_prefix(self, card: Card) -> Text:
        """Optional text inserted between the status prefix and the card label.
        Override to add e.g. a similarity score."""
        return Text("")

    # ── list rendering ─────────────────────────────────────────────────────────

    def _is_maybe(self, card: Card) -> bool:
        entry = self._deck.get_entry(card.oracle_id)
        return entry is not None and entry.is_maybe()

    def _item_content(self, card: Card, currency: str, in_deck_color: str = "") -> tuple[Text, bool]:
        """Return (label_text, is_selected) for a card row.

        Shared by _make_item and _refresh_results_for so the rendering logic
        lives in exactly one place.
        """
        maybe = self._is_maybe(card)
        count = 0 if maybe else self._card_count(card)
        base = card.display_label(currency, self._deck.get_printing_idx(card, currency))
        extra = self._card_extra_prefix(card)
        if maybe:
            pfx = Text(" [M] ", style=in_deck_color)
            return pfx + extra + base, True
        if count:
            pfx = Text(f"[{count}] " if count > 1 else " [+] ", style=in_deck_color)
            return pfx + extra + base, True
        return Text("     ") + extra + base, False

    def _in_deck_color(self) -> str:
        return self.app.theme_variables.get("success", "")

    def _rebuild_list(self, restore_index: bool = True) -> None:
        table = self.query_one(f"#{self._LIST_ID}", DataTable)
        if not table.columns:
            table.add_column("Card", key="card")
        old_row = table.cursor_row if restore_index else 0
        table.clear()
        currency = self._settings.currency
        in_deck_color = self._in_deck_color()
        for card in self._results:
            content, _ = self._item_content(card, currency, in_deck_color)
            table.add_row(content, key=card.oracle_id)
        if self._results:
            table.move_cursor(row=min(old_row, len(self._results) - 1))

    def _refresh_results_for(self, *oracle_ids: str) -> None:
        """Update only the rows whose oracle_id is in oracle_ids."""
        id_set = set(oracle_ids)
        table = self.query_one(f"#{self._LIST_ID}", DataTable)
        currency = self._settings.currency
        in_deck_color = self._in_deck_color()
        for card in self._results:
            if card.oracle_id not in id_set:
                continue
            content, _ = self._item_content(card, currency, in_deck_color)
            table.update_cell(card.oracle_id, "card", content)

    # ── events ─────────────────────────────────────────────────────────────────

    def on_input_changed(self, event: Input.Changed) -> None:
        if self._suggestions:
            self._suggestions.handle_input_changed(event)

    def on_query_input_debounced(self, event: QueryInput.Debounced) -> None:
        if self._suggestions:
            self._suggestions.handle_debounced(event, self._run_search)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if self._suggestions:
            self._suggestions.handle_list_selected(event, self._run_search)

    def on_key(self, event) -> None:
        if self._suggestions and self._suggestions.handle_key(event, self._run_search):
            return
        if event.key in ("down", "tab") and isinstance(self.focused, Input):
            if not (self._suggestions and self._suggestions.visible):
                table = self.query_one(f"#{self._LIST_ID}", DataTable)
                table.focus()
                if self._results:
                    table.move_cursor(row=0)
                event.stop()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id != self._LIST_ID:
            return
        idx = event.cursor_row
        card = self._results[idx] if idx is not None and 0 <= idx < len(self._results) else None
        self._current_card = card
        self.query_one(CardDetail).show_card(card, self._db, self._deck, self._settings)

    def on_card_detail_printing_selected(self, msg: CardDetail.PrintingSelected) -> None:
        entry = self._deck.get_entry_for_card(msg.oracle_id)
        if entry is not None:
            entry.printing_idx = msg.printing_idx
        else:
            self._deck.selected_printings[msg.oracle_id] = msg.printing_idx

    # ── actions ────────────────────────────────────────────────────────────────

    def action_toggle_card(self) -> None:
        if isinstance(self.focused, Input) or self._current_card is None:
            return
        card = self._current_card
        if self._deck.count_of(card.oracle_id) > 0:
            self._deck.remove_all(card.oracle_id)
        else:
            self._deck.add(card)
            entry = self._deck.get_entry(card.oracle_id)
            if entry is not None:
                for g in route_groups(card, self._deck, self._db):
                    entry.join_group(g.name)
        self._refresh_results_for(card.oracle_id)

    def action_increment_card(self) -> None:
        if isinstance(self.focused, Input) or self._current_card is None:
            return
        card = self._current_card
        if not card.allows_multiple():
            return
        is_new = self._deck.count_of(card.oracle_id) == 0
        self._deck.add(card)
        if is_new:
            entry = self._deck.get_entry(card.oracle_id)
            if entry is not None:
                for g in route_groups(card, self._deck, self._db):
                    entry.join_group(g.name)
        self._refresh_results_for(card.oracle_id)

    def action_decrement_card(self) -> None:
        if isinstance(self.focused, Input) or self._current_card is None:
            return
        if self._deck.count_of(self._current_card.oracle_id) > 0:
            self._deck.remove_one(self._current_card.oracle_id)
            self._refresh_results_for(self._current_card.oracle_id)

    def action_toggle_maybeboard(self) -> None:
        if isinstance(self.focused, Input) or self._current_card is None:
            return
        card = self._current_card
        entry = self._deck.get_entry(card.oracle_id)
        is_new = entry is None
        if is_new:
            self._deck.add(card)
            entry = self._deck.get_entry(card.oracle_id)
        if entry is not None:
            if entry.is_maybe():
                entry.leave_group(MAYBEBOARD)
            else:
                entry.join_group(MAYBEBOARD)
                if is_new:
                    for g in route_groups(card, self._deck, self._db):
                        entry.join_group(g.name)
        self._refresh_results_for(card.oracle_id)


class SearchScreen(CardListScreen):
    BINDINGS = [
        Binding("escape", "dismiss_screen", "Close"),
    ]

    CSS = CardListScreen.CSS + """
    SearchScreen { layout: vertical; background: $background; layers: default above; }
    #srch-bar {
        height: 3;
        padding: 0 1;
        background: $surface;
        border-bottom: solid $primary;
        align: left middle;
    }
    #srch-input { width: 1fr; }
    QueryInput.query-error { background: $error 25%; }
    QueryInput.query-error:focus { background: $error 35%; }
    """

    def __init__(
        self,
        db: CardDB,
        deck: Deck,
        settings: Settings,
        mode: str,
        group: Optional[Group] = None,
        post_filter: Optional[Callable[[Card], bool]] = None,
        title: Optional[str] = None,
        initial_query: str = "",
        filter_candidates: Optional[dict] = None,
    ) -> None:
        super().__init__(db, deck, settings)
        self._mode = mode
        self._group = group
        self._post_filter = post_filter
        self._title = title
        self._initial_query = initial_query
        self._suggestions = FilterSuggestions(self, "#srch-input", "#srch-suggest", filter_candidates or {})
        self._implied: Optional[Atom] = self._build_implied_node()

    def _compose_header(self) -> ComposeResult:
        with Horizontal(id="srch-bar"):
            yield QueryInput(placeholder=self._placeholder(), id="srch-input", select_on_focus=False, delay=1.0)
        yield ListView(id="srch-suggest", classes="filter-suggest")

    def _placeholder(self) -> str:
        if self._title:
            base = self._title
        else:
            base = {
                MODE_COMMANDER: "Search for a commander",
                MODE_PARTNER: "Search for a partner",
                MODE_GROUP: f"Add cards to '{self._group.name}'" if self._group else "Search cards",
            }.get(self._mode, "Search cards")
        return base + "  —  t:type  o:oracle  kw:partner  id:wubrg  c:rg  otag:ramp  mv>=3  eur<=1  -t:land"

    def on_mount(self) -> None:
        inp = self.query_one("#srch-input", QueryInput)
        if self._initial_query:
            inp.value = self._initial_query
            inp.cursor_position = len(self._initial_query)
        self._run_search(self._initial_query)
        inp.focus()

    _COLOR_CHOICE_TEXT = "is your commander, choose a color before the game begins"

    def _maybe_prompt_color_choice(
        self, entry: CardEntry, get_entry: Callable[[], Optional[CardEntry]]
    ) -> None:
        if not any(self._COLOR_CHOICE_TEXT in f.oracle_text.lower() for f in entry.card.faces):
            return
        def on_color(color: Optional[str]) -> None:
            if color and get_entry() is entry:
                entry.color_identity_override = [color]
        self.app.push_screen(ColorChoiceModal(entry.card.name), callback=on_color)

    # ── search ─────────────────────────────────────────────────────────────────

    def _card_count(self, card: Card) -> int:
        """Mode-aware: returns 1 when card occupies the commander/partner slot."""
        if self._mode == MODE_COMMANDER:
            return 1 if self._deck.commander and self._deck.commander.card.oracle_id == card.oracle_id else 0
        if self._mode == MODE_PARTNER:
            return 1 if self._deck.partner and self._deck.partner.card.oracle_id == card.oracle_id else 0
        return self._deck.count_of(card.oracle_id)

    def _run_search(self, query: str) -> None:
        node = parse_query(query)
        implied = self._implied_node()
        if implied is not None:
            node = And([implied] + (node.children if isinstance(node, And) else [node]))

        results = self._db.query(node)

        if self._mode == MODE_COMMANDER:
            results = [
                c for c in results
                if (c.has_type("legendary") and c.has_type("creature"))
                or c.has_oracle("can be your commander")
            ]
        elif self._mode == MODE_PARTNER and self._post_filter is not None:
            results = [c for c in results if self._post_filter(c)]

        self._results = results[:300]
        self._rebuild_list(restore_index=False)

    def _build_implied_node(self) -> Optional[Atom]:
        if self._mode == MODE_GROUP:
            ci = self._deck_color_identity()
            if ci:
                return _parse_colon_atom("id", "".join(sorted(ci)))
        return None

    def _implied_node(self) -> Optional[Atom]:
        return self._implied

    # ── actions (override base with mode-awareness and input-focus guard) ───────

    def action_dismiss_screen(self) -> None:
        self.dismiss(self.query_one("#srch-input", QueryInput).value)

    def action_toggle_card(self) -> None:
        if isinstance(self.focused, Input) or self._current_card is None:
            return
        card = self._current_card
        changed: set[str] = {card.oracle_id}
        if self._mode == MODE_COMMANDER:
            if self._deck.commander:
                changed.add(self._deck.commander.card.oracle_id)
            if self._deck.commander and self._deck.commander.card.oracle_id == card.oracle_id:
                new_cmd: CardEntry | None = None
            else:
                new_cmd = self._deck.make_entry(card, CardRole.COMMANDER)
                self._maybe_prompt_color_choice(new_cmd, lambda: self._deck.commander)
            self._deck.set_commander(new_cmd)
            if self._deck.partner is not None:
                info = partner_mode(new_cmd.card) if new_cmd else None
                if info is None or not partner_filter(info)(self._deck.partner.card):
                    self._deck.set_partner(None)
        elif self._mode == MODE_PARTNER:
            if self._deck.partner:
                changed.add(self._deck.partner.card.oracle_id)
            if self._deck.partner and self._deck.partner.card.oracle_id == card.oracle_id:
                self._deck.set_partner(None)
            else:
                new_partner = self._deck.make_entry(card, CardRole.PARTNER)
                self._maybe_prompt_color_choice(new_partner, lambda: self._deck.partner)
                self._deck.set_partner(new_partner)
        elif self._mode == MODE_GROUP:
            if self._deck.count_of(card.oracle_id) > 0:
                self._deck.remove_all(card.oracle_id)
            else:
                self._deck.add(card)
                entry = self._deck.get_entry(card.oracle_id)
                if entry is not None:
                    targets = route_groups(card, self._deck, self._db)
                    if not targets and self._group is not None:
                        targets = [self._group]
                    for g in targets:
                        entry.join_group(g.name)
        self._refresh_results_for(*changed)

    def action_increment_card(self) -> None:
        if isinstance(self.focused, Input) or self._current_card is None:
            return
        card = self._current_card
        if self._mode != MODE_GROUP or not card.allows_multiple():
            return
        is_new = self._deck.count_of(card.oracle_id) == 0
        self._deck.add(card)
        if is_new:
            entry = self._deck.get_entry(card.oracle_id)
            if entry is not None:
                targets = route_groups(card, self._deck, self._db)
                if not targets and self._group is not None:
                    targets = [self._group]
                for g in targets:
                    entry.join_group(g.name)
        self._refresh_results_for(card.oracle_id)

    def action_decrement_card(self) -> None:
        # Stricter than base: blocks when input is focused; only applies in group mode.
        if isinstance(self.focused, Input) or self._current_card is None:
            return
        if self._mode == MODE_GROUP and self._deck.count_of(self._current_card.oracle_id) > 0:
            self._deck.remove_one(self._current_card.oracle_id)
            self._refresh_results_for(self._current_card.oracle_id)

    def action_toggle_maybeboard(self) -> None:
        # Stricter than base: blocks when input is focused; only applies in group mode.
        if isinstance(self.focused, Input) or self._current_card is None:
            return
        if self._mode != MODE_GROUP:
            return
        card = self._current_card
        entry = self._deck.get_entry(card.oracle_id)
        if entry is None:
            self._deck.add(card)
            entry = self._deck.get_entry(card.oracle_id)
        if entry is not None:
            if entry.is_maybe():
                entry.leave_group(MAYBEBOARD)
            else:
                entry.join_group(MAYBEBOARD)
        self._refresh_results_for(card.oracle_id)
