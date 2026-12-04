import json
import os
import re
from collections import defaultdict
import threading
from typing import List, Any, Dict, Set, Tuple

from BaseClasses import Region, Tutorial, ItemClassification, CollectionState, Callable, LocationProgressType, \
    MultiWorld, Item, Location, Entrance
from worlds.AutoWorld import WebWorld, World
from worlds.Files import APPlayerContainer
from worlds.LauncherComponents import launch_subprocess, components, Component, Type
from rule_builder.rules import Has

from .Items import FF12OpenWorldItem, item_data_table, item_table, filler_items, filler_weights
from .Locations import FF12OpenWorldLocation, location_data_table, location_table
from .Options import FF12OpenWorldGameOptions
from .Regions import region_data_table
from .Rules import rule_data_table, entrance_rule_data_table, entrance_rule_difficulty_table, \
    elixir_shop_rule_table, location_trait_data_table
from .Events import event_data_table, FF12OpenWorldEventData
from .RuleLogic import state_has_characters, DifficultyAccessRule, DIFFICULTY_RANGE


def launch_client(*args):
    from .Client import launch
    launch_subprocess(launch, name="FF12 Open World Client", args=args)


components.append(Component("FF12 Open World Client",
                            func=launch_client, component_type=Type.CLIENT,
                            game_name="Final Fantasy 12 Open World", supports_uri=True))

character_names = ["Vaan", "Ashe", "Fran", "Balthier", "Basch", "Penelo"]

# Trial 100's reward. Clearing the last trials needs elixirs, which only one clan shop sells per seed.
TRIAL_100_REWARD_ID = "919C"


def copy_difficulty_access(old: CollectionState, new: CollectionState) -> CollectionState:
    # A copy holds the same items, so what was reachable in the original still is.
    known = getattr(old, "ff12_difficulty_access", None)
    if known is not None:
        new.ff12_difficulty_access = {player: difficulties.copy() for player, difficulties in known.items()}
    return new


CollectionState.additional_copy_functions.append(copy_difficulty_access)


class FF12OpenWorldContainer(APPlayerContainer):
    """AP container for FF12 Open World output, carrying mod JSON payload inside."""
    game: str = "Final Fantasy 12 Open World"
    patch_file_ending: str = ".apff12ow"

    def __init__(self, *args: Any, data: Dict[str, Any] = None, **kwargs: Any) -> None:
        self.data = data or {}
        super().__init__(*args, **kwargs)

    def write_contents(self, opened_zipfile) -> None:
        # Write the JSON content used by the FF12 Open World mod tool
        opened_zipfile.writestr("seed.json", json.dumps(self.data))
        # Write the AP manifest last
        super().write_contents(opened_zipfile)


class FF12OpenWorldWebWorld(WebWorld):
    theme = "ocean"

    tutorials = [Tutorial(
        "Multiworld Setup Guide",
        "A guide to playing Final Fantasy 12 Open World multiworld.",
        "English",
        "multiworld_en.md",
        "multiworld/en",
        ["Bartz24"]
    )]


class FF12OpenWorldWorld(World):
    """TODO"""

    game = "Final Fantasy 12 Open World"
    data_version = 3
    web = FF12OpenWorldWebWorld()
    options_dataclass = FF12OpenWorldGameOptions
    options: FF12OpenWorldGameOptions
    location_name_to_id = location_table
    item_name_to_id = item_table

    ut_can_gen_without_yaml = True

    def __init__(self, world: MultiWorld, player: int):
        super().__init__(world, player)
        self.selected_treasures = []
        self.used_items: set[str] = set()
        self.character_order = list(range(6))
        # Dictionary of excluded location names to their item name and count
        self.excluded_locations: Dict[str, tuple[str, int]] = {}
        self.re_gen_data: Dict[str, Any] = {}
        self.origin_region_name = "Initial"
        self.elixir_shop: int = -1
        self.locations_by_difficulty: Dict[int, List[Location]] = {}
        self.entrances_by_difficulty: Dict[int, List[Entrance]] = {}
        self.difficulty_tier_regions: Dict[int, Set[str]] = {}
        self.moogle_hints: list[dict[str, Any]] = []
        self.moogle_hints_ready = threading.Event()


    def create_item(self, name: str) -> FF12OpenWorldItem:
        return FF12OpenWorldItem(name, item_data_table[name].classification, item_data_table[name].code, self.player)

    def create_items(self) -> None:
        self.used_items.clear()
        item_pool: List[FF12OpenWorldItem] = []
        progression_items = [name for name, data in item_data_table.items()
                             if data.classification & ItemClassification.progression and
                             "APOnly" not in data.traits and
                             name != "Writ of Transit"]
        if self.options.bahamut_unlock == "random_location":
            progression_items.append("Writ of Transit")

        for name in progression_items:
            for _ in range(item_data_table[name].duplicateAmount):
                item_pool.append(self.create_item(name))

        abilities = [name for name, data in item_data_table.items()
                     if item_data_table["Cure"].code <= data.code <= item_data_table["Gil Toss"].code]
        # Select a random 50% to 75% of the abilities
        ability_count = self.multiworld.random.randint(len(abilities) // 2, len(abilities) * 3 // 4)
        selected_abilities = self.multiworld.random.sample(abilities, k=ability_count)
        self.add_to_pool(item_pool, selected_abilities)

        other_useful_items = [name for name, data in item_data_table.items()
                              if data.classification & ItemClassification.useful and name not in abilities]
        self.add_to_pool(item_pool, other_useful_items)

        # Get count of non event locations
        non_events = len([location for location in self.multiworld.get_locations(self.player)
                          if location.name not in event_data_table.keys()])

        filler_count = non_events - len(item_pool)
        if self.options.bahamut_unlock != "random_location":
            filler_count -= 1

        # Add filler items to the pool
        for _ in range(filler_count):
            filler = self.get_filler_item_name()
            self.used_items.add(filler)
            item_pool.append(self.create_item(filler))

        # Set excluded location filler items
        for location_name, _ in self.excluded_locations.items():
            filler = self.get_excluded_filler_item_name(location_name)
            self.used_items.add(filler)

            item_name = filler
            count = item_data_table[filler].amount
            self.excluded_locations[location_name] = (item_name, count)

        self.multiworld.itempool += item_pool

    def add_to_pool(self, item_pool, other_useful_items):
        for name in other_useful_items:
            self.used_items.add(name)
            for _ in range(item_data_table[name].duplicateAmount):
                item_pool.append(self.create_item(name))

    def create_regions(self) -> None:
        # Create regions.
        for region_name in region_data_table.keys():
            region = Region(region_name, self.player, self.multiworld)
            self.multiworld.regions.append(region)

        # Add connections
        for region_name, data in region_data_table.items():
            region = self.multiworld.get_region(region_name, self.player)
            region.add_exits(region_data_table[region_name].connecting_regions)

        if len(self.re_gen_data) > 0:
            locations_to_add = self.re_gen_data["re_gen_locations"]
            self.selected_treasures = self.re_gen_data["treasures"]

            # Place randomly selected locations.
            for location_name in locations_to_add:
                if location_name in location_data_table:
                    location_data = location_data_table[location_name]
                    region = self.multiworld.get_region(location_data.region, self.player)

                    # If it's excluded, add it to the excluded locations dictionary with an empty item
                    classification = self.get_loc_classification(location_name)
                    if classification == LocationProgressType.EXCLUDED:
                        self.excluded_locations[location_name] = ("", 0)
                        continue

                    # Add 1 since data offsets are 0 based and AP doesn't allow 0 used as a location address.
                    region.add_locations({location_name: location_data.address}, FF12OpenWorldLocation)
                    self.multiworld.get_location(location_name, self.player).progress_type = classification

            # Add events
            for event_name, data in event_data_table.items():
                if not self.is_event_possible(event_name):
                    continue
                region = self.multiworld.get_region(data.region, self.player)
                region.locations.append(FF12OpenWorldLocation(self.player, event_name, None, region))
            return

        # Select random treasure type locations. Respawn ids are banked per map by the mod,
        # so this is no longer capped at the game's 256 of them.
        treasure_names = [name for name, data in location_data_table.items()
                          if data.type == "treasure"]
        locations_to_add = self.multiworld.random.sample(
            treasure_names,
            k=min(self.options.treasure_count.value, len(treasure_names)))

        self.selected_treasures = [loc for loc in locations_to_add]

        # Add first index reward locations.
        reward_names = [name for name, data in location_data_table.items()
                        if data.type == "reward" and data.secondary_index == 0]
        locations_to_add += reward_names

        # Select 5-9 random starting inventory locations for each character.
        for character in range(6):
            starting_inventory_names = [name for name, data in location_data_table.items()
                                        if data.type == "inventory" and int(data.str_id) == character]
            locations_to_add += self.multiworld.random.sample(starting_inventory_names,
                                                              k=self.multiworld.random.randint(5, 9))

        secondary_reward_names = [name for name, data in location_data_table.items()
                                  if data.type == "reward" and data.secondary_index > 0]

        # Add half of the secondary reward locations randomly.
        secondary_added = self.multiworld.random.sample(secondary_reward_names,
                                                        k=len(secondary_reward_names) // 2)
        locations_to_add += secondary_added

        # Add enough non excluded secondary reward locations to meet at least progression + useful item counts.
        remaining_non_excluded_secondary = [name for name in secondary_reward_names
                               if name not in locations_to_add and
                               self.get_loc_classification(name) != LocationProgressType.EXCLUDED]
        secondary_needed = 0
        for _, data in item_data_table.items():
            if data.classification & (ItemClassification.progression | ItemClassification.useful):
                secondary_needed += data.duplicateAmount
        # Subtract already added non-excludedsecondary rewards
        secondary_needed -= len([name for name in secondary_added
                                       if self.get_loc_classification(name) != LocationProgressType.EXCLUDED])
        secondary_needed = min(len(remaining_non_excluded_secondary), secondary_needed)

        if secondary_needed > 0:
            locations_to_add += self.multiworld.random.sample(remaining_non_excluded_secondary,
                                                                k=secondary_needed)

        # Place randomly selected locations.
        for location_name in locations_to_add:
            location_data = location_data_table[location_name]
            region = self.multiworld.get_region(location_data.region, self.player)

            # If it's excluded, add it to the excluded locations dictionary with an empty item
            classification = self.get_loc_classification(location_name)
            if classification == LocationProgressType.EXCLUDED:
                self.excluded_locations[location_name] = ("", 0)
                continue

            region.add_locations({location_name: location_data.address}, FF12OpenWorldLocation)
            self.multiworld.get_location(location_name, self.player).progress_type = classification

        # Add events
        for event_name, data in event_data_table.items():
            if not self.is_event_possible(event_name):
                continue
            region = self.multiworld.get_region(data.region, self.player)
            region.locations.append(FF12OpenWorldLocation(self.player, event_name, None, region))

        # from Utils import visualize_regions
        # visualize_regions(self.get_region("Initial"), "ff12_open_world_regions.puml")

    def is_event_possible(self, event_name: str) -> bool:
        """Events whose rule can never pass with the chosen options (the advanced chocobo routes when they're off)
        are left out, so they don't sit in the world as locations nothing can reach."""
        rule = rule_data_table.get(event_name)
        return rule is None or not rule.resolve(self).always_false

    def get_loc_classification(self, location_name: str) -> LocationProgressType:
        location_data = location_data_table[location_name]

        # Check for special progression locations which unlock Bahamut and must be available for progression.
        if (self.options.bahamut_unlock == "defeat_cid_2" and
                location_name == "Pharos of Ridorana - Defeat Famfrit and Cid 2 Reward (1)"):
            return LocationProgressType.DEFAULT
        if (self.options.bahamut_unlock == "defeat_shadowseer" and
                location_name == "Clan Hall - Hunt 44: Shadowseer Reward (1)"):
            return LocationProgressType.DEFAULT
        if (self.options.bahamut_unlock == "defeat_yiazmat" and
                location_name == "Clan Hall - Hunt 45: Yiazmat Reward (1)"):
            return LocationProgressType.DEFAULT
        if (self.options.bahamut_unlock == "defeat_omega" and
                location_name == "Clan Hall - Clan Boss: Omega Mark XII Reward (1)"):
            return LocationProgressType.DEFAULT
        if (self.options.bahamut_unlock == "collect_pinewood_chops" and
                location_name == "Archades - Sandalwood Chop Reward (1)"):
            return LocationProgressType.DEFAULT
        if (self.options.bahamut_unlock == "collect_espers" and
                location_name == "Clan Hall - Clan Esper: Control 13 Reward (1)"):
            return LocationProgressType.DEFAULT

        if location_data.type == "treasure" and not self.options.include_treasures:
            return LocationProgressType.EXCLUDED
        if location_data.type == "reward":
            if 0x9134 <= int(location_data.str_id, 16) <= 0x914F and not self.options.include_chops:
                return LocationProgressType.EXCLUDED
            if 0x9153 <= int(location_data.str_id, 16) <= 0x916A and not self.options.include_black_orbs:
                return LocationProgressType.EXCLUDED
            if 0x9090 <= int(location_data.str_id, 16) <= 0x90AE and not self.options.include_trophy_rare_games:
                return LocationProgressType.EXCLUDED
            if 0x90F9 <= int(location_data.str_id, 16) <= 0x90FE and not self.options.include_trophy_rare_games:
                return LocationProgressType.EXCLUDED
            if 0x90F3 <= int(location_data.str_id, 16) <= 0x90F8 and not self.options.include_trophy_turn_ins:
                return LocationProgressType.EXCLUDED
            if 0x90FF <= int(location_data.str_id, 16) <= 0x911D and not self.options.include_trophy_turn_ins:
                return LocationProgressType.EXCLUDED
            if re.search(r"Hunt \d+:", location_name) and not self.options.include_hunt_rewards:
                return LocationProgressType.EXCLUDED
            if location_data.str_id == "916D" and not self.options.include_hunt_rewards:  # Flowering Cactoid
                return LocationProgressType.EXCLUDED
            if location_data.str_id == "9172" and not self.options.include_hunt_rewards:  # White Mousse
                return LocationProgressType.EXCLUDED
            if location_data.str_id == "9174" and not self.options.include_hunt_rewards:  # Enkelados
                return LocationProgressType.EXCLUDED
            if location_data.str_id == "9177" and not self.options.include_hunt_rewards:  # Vorpal Bunny
                return LocationProgressType.EXCLUDED
            if location_data.str_id == "9178" and not self.options.include_hunt_rewards:  # Croakadile
                return LocationProgressType.EXCLUDED
            if location_data.str_id == "9179" and not self.options.include_hunt_rewards:  # Lindwyrm
                return LocationProgressType.EXCLUDED
            if location_data.str_id == "917B" and not self.options.include_hunt_rewards:  # Orthros
                return LocationProgressType.EXCLUDED
            if location_data.str_id == "917F" and not self.options.include_hunt_rewards:  # Fafnir
                return LocationProgressType.EXCLUDED
            if location_data.str_id == "9180" and not self.options.include_hunt_rewards:  # Marilith
                return LocationProgressType.EXCLUDED
            if location_data.str_id == "9181" and not self.options.include_hunt_rewards:  # Vyraal
                return LocationProgressType.EXCLUDED
            if "Clan Rank:" in location_name and not self.options.include_clan_hall_rewards:
                return LocationProgressType.EXCLUDED
            if "Clan Boss:" in location_name and not self.options.include_clan_hall_rewards:
                return LocationProgressType.EXCLUDED
            if "Clan Esper:" in location_name and not self.options.include_clan_hall_rewards:
                return LocationProgressType.EXCLUDED
            trial_stage = self.get_trial_stage(location_name)
            if trial_stage is not None and trial_stage > self.options.max_trial_stage:
                return LocationProgressType.EXCLUDED
        return location_data.classification

    @staticmethod
    def get_trial_stage(location_name: str):
        """The Trial Mode stage a reward is for, from its Trial10..Trial100 trait, or None."""
        for trait in location_trait_data_table.get(location_name, ()):
            if trait.startswith("Trial") and trait[len("Trial"):].isdigit():
                return int(trait[len("Trial"):])
        return None

    def get_filler_item_name(self) -> str:
        filler = self.multiworld.random.choices(filler_items, weights=filler_weights)[0]
        if filler == "Seitengrat" and not self.options.allow_seitengrat:
            filler = "Dhanusha"
        return filler

    # Special filler item for excluded locations which are limited based on the type and index of the location.
    def get_excluded_filler_item_name(self, location_name: str) -> str:
        location = location_data_table[location_name]

        valid = False
        filler = ""
        while not valid:
            filler = self.get_filler_item_name()
            if location.type == "reward":
                # The first index of a reward location must be gil.
                if location.secondary_index == 0:
                    valid = item_data_table[filler].code >= item_data_table["1 Gil"].code
                    continue
                # The second index of a reward location must not be gil.
                else:
                    valid = item_data_table[filler].code < item_data_table["1 Gil"].code
                    continue
            elif location.type == "inventory":
                # Inventory locations cannot have gil.
                valid = item_data_table[filler].code < item_data_table["1 Gil"].code
                continue

            valid = True

        return filler

    def set_rules(self) -> None:
        scaling = bool(self.options.difficulty_progressive_scaling)

        location_rules: Dict[Location, Any] = {}
        for location in self.multiworld.get_locations(self.player):
            rule = rule_data_table.get(location.name)
            location_data = location_data_table.get(location.name)
            if rule is not None and location_data is not None and location_data.str_id == TRIAL_100_REWARD_ID \
                    and self.elixir_shop in elixir_shop_rule_table:
                rule = rule & elixir_shop_rule_table[self.elixir_shop]
            location_rules[location] = rule

        entrance_rules: Dict[Entrance, Any] = {}
        for region in self.multiworld.regions:
            if region.player != self.player:
                continue
            for entrance in region.exits:
                entrance_tuple = (entrance.parent_region.name, entrance.connected_region.name)
                if entrance_tuple in entrance_rule_data_table:
                    entrance_rules[entrance] = entrance_rule_data_table[entrance_tuple]

        # The difficulty rule depends on the base rules' region dependencies, so those come first.
        if scaling:
            self.group_by_difficulty()
            self.group_difficulty_regions(location_rules, entrance_rules)

        for location, rule in location_rules.items():
            if scaling:
                difficulty_rule = DifficultyAccessRule(self.get_difficulty(location.name))
                rule = difficulty_rule if rule is None else rule & difficulty_rule
            if rule is not None:
                self.set_rule(location, rule)

        for entrance, rule in entrance_rules.items():
            if scaling:
                entrance_tuple = (entrance.parent_region.name, entrance.connected_region.name)
                rule = rule & DifficultyAccessRule(entrance_rule_difficulty_table[entrance_tuple])
            self.set_rule(entrance, rule)

        # Set event locked items
        for event_name, event_data in event_data_table.items():
            if not self.is_event_possible(event_name):
                continue
            location = self.multiworld.get_location(event_name, self.player)
            location.place_locked_item(self.create_event(event_data.item))

        if self.options.bahamut_unlock == "defeat_cid_2":
            self.multiworld.get_location("Pharos of Ridorana - Defeat Famfrit and Cid 2 Reward (1)", self.player).place_locked_item(
                self.create_item("Writ of Transit"))
        elif self.options.bahamut_unlock == "defeat_shadowseer":
            self.multiworld.get_location("Clan Hall - Hunt 44: Shadowseer Reward (1)", self.player).place_locked_item(
                self.create_item("Writ of Transit"))
        elif self.options.bahamut_unlock == "defeat_yiazmat":
            self.multiworld.get_location("Clan Hall - Hunt 45: Yiazmat Reward (1)", self.player).place_locked_item(
                self.create_item("Writ of Transit"))
        elif self.options.bahamut_unlock == "defeat_omega":
            self.multiworld.get_location("Clan Hall - Clan Boss: Omega Mark XII Reward (1)", self.player).place_locked_item(
                self.create_item("Writ of Transit"))
        elif self.options.bahamut_unlock == "collect_pinewood_chops":
            self.multiworld.get_location("Archades - Sandalwood Chop Reward (1)", self.player).place_locked_item(
                self.create_item("Writ of Transit"))
        elif self.options.bahamut_unlock == "collect_espers":
            self.multiworld.get_location("Clan Hall - Clan Esper: Control 13 Reward (1)", self.player).place_locked_item(
                self.create_item("Writ of Transit"))

        # Completion condition.
        self.set_completion_rule(Has("Victory"))

    def group_by_difficulty(self) -> None:
        self.locations_by_difficulty = defaultdict(list)
        for loc in self.multiworld.get_locations(self.player):
            if loc.name in location_data_table:
                self.locations_by_difficulty[location_data_table[loc.name].difficulty].append(loc)

        self.entrances_by_difficulty = defaultdict(list)
        for entrance in self.multiworld.get_entrances(self.player):
            entrance_tuple = (entrance.parent_region.name, entrance.connected_region.name)
            self.entrances_by_difficulty[entrance_rule_difficulty_table[entrance_tuple]].append(entrance)

    def group_difficulty_regions(self, location_rules: Dict[Location, Any],
                                 entrance_rules: Dict[Entrance, Any]) -> None:
        self.difficulty_tier_regions = {}
        top = max([*self.locations_by_difficulty.keys(), *self.entrances_by_difficulty.keys(), 0])
        for tier in range(top + 1):
            regions: Set[str] = set(self.difficulty_region_dependencies(tier))
            for location in self.locations_by_difficulty.get(tier, ()):
                regions.add(location.parent_region.name)
                regions.update(self.rule_regions(location_rules.get(location)))
            for entrance in self.entrances_by_difficulty.get(tier, ()):
                regions.add(entrance.parent_region.name)
                regions.update(self.rule_regions(entrance_rules.get(entrance)))
            self.difficulty_tier_regions[tier] = regions

    def rule_regions(self, rule: Any) -> Set[str]:
        if rule is None:
            return set()
        return set(rule.resolve(self).region_dependencies().keys())

    def difficulty_region_dependencies(self, difficulty: int) -> Tuple[str, ...]:
        regions: Set[str] = set()
        for tier in range(max(0, difficulty - DIFFICULTY_RANGE), difficulty):
            regions.update(self.difficulty_tier_regions.get(tier, ()))
        return tuple(sorted(regions))

    def get_difficulty(self, name: str) -> int:
        if name in location_data_table:
            return location_data_table[name].difficulty
        if name in event_data_table:
            return event_data_table[name].difficulty
        raise Exception(f"Could not find the difficulty for {name}.")

    def state_has_difficulty_access(self, state: CollectionState, difficulty: int, player: int,
                                    difficulty_range: int) -> bool:
        if not state_has_characters(state, difficulty, player):
            return False

        if difficulty == 0:
            return True

        known = getattr(state, "ff12_difficulty_access", None)
        if known is None:
            known = {}
            state.ff12_difficulty_access = known
        opened = known.setdefault(player, set())
        if difficulty in opened:
            return True

        for tier in range(max(0, difficulty - difficulty_range), difficulty):
            if any(loc.can_reach(state) for loc in self.locations_by_difficulty.get(tier, ())) or \
                    any(entrance.can_reach(state) for entrance in self.entrances_by_difficulty.get(tier, ())):
                opened.add(difficulty)
                return True

        return False

    def remove(self, state: CollectionState, item: Item) -> bool:
        changed = super().remove(state, item)
        if changed:
            known = getattr(state, "ff12_difficulty_access", None)
            if known is not None:
                known.pop(self.player, None)
        return changed

    def create_event(self, event_item: str) -> FF12OpenWorldItem:
        name = event_item
        if name in character_names:
            name = character_names[self.character_order[character_names.index(name)]]
        return FF12OpenWorldItem(name, ItemClassification.progression, None, self.player)

    def generate_early(self) -> None:
        if self.options.shuffle_main_party:
            self.multiworld.random.shuffle(self.character_order)

        self.elixir_shop = self.multiworld.random.choice(sorted(elixir_shop_rule_table.keys()))

        # Universal tracker stuff, shouldn't do anything in standard gen
        if hasattr(self.multiworld, "re_gen_passthrough"):
            if self.game in self.multiworld.re_gen_passthrough:
                self.re_gen_data = self.multiworld.re_gen_passthrough[self.game]
                self.character_order = self.re_gen_data["characters"]
                self.elixir_shop = self.re_gen_data.get("elixir_shop", -1)
                options = self.re_gen_data["options"]
                self.options.shuffle_main_party = options["shuffle_main_party"]
                self.options.difficulty_progressive_scaling = options["difficulty_progressive_scaling"]
                self.options.include_treasures = options["include_treasures"]
                self.options.treasure_count = options.get("treasure_count", 255)
                self.options.include_chops = options["include_chops"]
                self.options.include_black_orbs = options["include_black_orbs"]
                self.options.include_trophy_rare_games = options["include_trophy_rare_games"]
                self.options.include_trophy_turn_ins = options["include_trophy_turn_ins"]
                self.options.include_hunt_rewards = options["include_hunt_rewards"]
                self.options.include_clan_hall_rewards = options["include_clan_hall_rewards"]
                # Older slot data predates the option, when every trial stage was included.
                # Keep this at 100 regardless of the option's default.
                self.options.max_trial_stage = options.get("max_trial_stage", 100)
                self.options.allow_seitengrat = options["allow_seitengrat"]
                self.options.allow_advanced_chocobo_routes = options.get("allow_advanced_chocobo_routes", 1)
                self.options.bahamut_unlock = options["bahamut_unlock"]

    def get_item_display(self, loc) -> str:
        if loc.item is None:
            return ""
        if loc.item.player == self.player:
            return loc.item.name
        return f"{self.multiworld.get_player_name(loc.item.player)}'s {loc.item.name}"

    def generate_moogle_hints(self, hintable_items: list[Item]) -> list:
        hint_type = self.options.moogle_hints.value
        if hint_type == 0:
            return []

        self.random.shuffle(hintable_items)
        writ_id = item_data_table["Writ of Transit"].code
        pinewood_chop_id = item_data_table["Pinewood Chop"].code
        sandalwood_chop_id = item_data_table["Sandalwood Chop"].code
        black_orb_id = item_data_table["Black Orb"].code
        rab_aero_id = item_data_table["Rabanastre Aeropass"].code
        balf_aero_id = item_data_table["Balfonheim Aeropass"].code
        assert rab_aero_id is not None
        assert balf_aero_id is not None
        def hint_text(item: Item, hint_type: int) -> str:
            if not item.location:
                raise ValueError("Tried to generate a hint for an item without a location?")

            if item.location.player == self.player:
                slot = "Your"
            else:
                slot = self.multiworld.get_player_name(item.location.player) + "'s"
            match hint_type:
                case 1:  # Exact
                    return f"{slot} {item.location.name} has {item.name}"
                case 2:  # Vague Type
                    item_type = "an Important Key Item"
                    if item.game == self.game:
                        assert item.code is not None
                        if item.code == writ_id:
                            item_type = "a Writ of Transit"
                        elif item.code in [pinewood_chop_id, sandalwood_chop_id]:
                            item_type = "a Chop"
                        elif item.code == black_orb_id:
                            item_type = "a Black Orb"
                        elif rab_aero_id <= item.code <= balf_aero_id:
                            item_type = "an Aeropass"

                    return f"{slot} {item.location.name} has {item_type}"

                case 3:  # Vague Location
                    if item.location.parent_region is not None:
                        return f"{slot} {item.location.parent_region.name} has {item.name}"
                    return f"{slot} has {item.name}"

                case 4:
                    return f"{slot} {item.location.name} has ???"

                case _:
                    return "Cannot generate hint"
        hints = []
        for i in range(35):
            hint_type = self.options.moogle_hints.value
            if hint_type == 5:  # Random per-hint
                hint_type = self.random.randint(1, 4)
            hint_data: dict[str, Any] = {
                "text": hint_text(hintable_items[i], hint_type)
            }
            if hint_type == 1:
                hint_data["create_hint"] = (hintable_items[i].location.player, hintable_items[i].location.address)
            hints.append(hint_data)

        return hints

    def generate_output(self, output_directory: str) -> None:
        spheres: List[Dict[str, Any]] = []
        cur_sphere = 0
        hintable_items: list[Item] = []
        for locations in self.multiworld.get_spheres():
            for loc in locations:
                if loc.item and loc.address and loc.item.classification == ItemClassification.progression and cur_sphere > 3 and \
                        (loc.player == self.player or loc.item.player == self.player):
                    hintable_items.append(loc.item)

                # Skip locations that are not for this player
                if loc.player != self.player:
                    continue

                if loc.name in location_data_table.keys():
                    spheres.append({"name": loc.name,
                                    "id": location_data_table[loc.name].str_id,
                                    "index": location_data_table[loc.name].secondary_index,
                                    "item_display": self.get_item_display(loc),
                                    "item_name": loc.item.name if loc.item else "",
                                    "item_player": self.multiworld.get_player_name(loc.item.player) if loc.item else "",
                                    "item_flags": int(loc.item.classification) if loc.item else 0,
                                    "sphere": cur_sphere})
                elif loc.name in event_data_table.keys():
                    spheres.append({"name": loc.name,
                                    "id": loc.name[:loc.name.index(" Event ")],
                                    "item": event_data_table[loc.name].item,
                                    "sphere": cur_sphere})
            cur_sphere += 1

        self.moogle_hints = self.generate_moogle_hints(hintable_items)
        self.moogle_hints_ready.set()

        seed_name = self.multiworld.seed_name + "_" + self.multiworld.get_player_name(self.player)
        data = {
            "seed": seed_name,  # to identify the seed
            "type": "archipelago",  # to identify the seed type
            "archipelago": {
                "version": self.world_version.as_simple_string(),
                "used_items": list(self.used_items),  # Lets the seed generator fill shops with unused items
                # Store selected treasures for tracking
                "treasures": [
                    {"map": location_data_table[loc].str_id, "index": location_data_table[loc].secondary_index}
                    for loc in self.selected_treasures],
                "character_order": self.character_order,
                "allow_seitengrat": self.options.allow_seitengrat.value,
                "elixir_shop": self.elixir_shop,
                "spheres": spheres,
                "filler_item_placements": [
                    {"id": location_data_table[loc].str_id,
                     "index": location_data_table[loc].secondary_index,
                     "item": self.excluded_locations[loc][0],
                     "amount": self.excluded_locations[loc][1]}
                    for loc in self.excluded_locations.keys()
                ],
                "moogle_hints": self.moogle_hints
            }
        }
        # Package output using an APPlayerContainer for consistency with other worlds
        mod_name = self.multiworld.get_out_file_name_base(self.player)
        container = FF12OpenWorldContainer(
            path=os.path.join(output_directory, f"{mod_name}{FF12OpenWorldContainer.patch_file_ending}"),
            player=self.player,
            player_name=self.multiworld.get_file_safe_player_name(self.player),
            server="",
            data=data,
        )
        container.write()

    def fill_slot_data(self) -> dict[str, Any]:
        self.moogle_hints_ready.wait()
        return {
            "treasures": self.selected_treasures,
            "re_gen_locations": [location.name for location in self.multiworld.get_locations(self.player)],
            "characters": self.character_order,
            "elixir_shop": self.elixir_shop,
            "moogle_hints": [h.get("create_hint") for h in self.moogle_hints],
            "options": {
                "shuffle_main_party": self.options.shuffle_main_party.value,
                "difficulty_progressive_scaling": self.options.difficulty_progressive_scaling.value,
                "include_treasures": self.options.include_treasures.value,
                "treasure_count": self.options.treasure_count.value,
                "include_chops": self.options.include_chops.value,
                "include_black_orbs": self.options.include_black_orbs.value,
                "include_trophy_rare_games": self.options.include_trophy_rare_games.value,
                "include_trophy_turn_ins": self.options.include_trophy_turn_ins.value,
                "include_hunt_rewards": self.options.include_hunt_rewards.value,
                "include_clan_hall_rewards": self.options.include_clan_hall_rewards.value,
                "max_trial_stage": self.options.max_trial_stage.value,
                "allow_seitengrat": self.options.allow_seitengrat.value,
                "allow_advanced_chocobo_routes": self.options.allow_advanced_chocobo_routes.value,
                "bahamut_unlock": self.options.bahamut_unlock.value
            }
        }

    # From Tunic implementation
    # For the universal tracker, doesn't get called in standard gen
    @staticmethod
    def interpret_slot_data(slot_data: Dict[str, Any]) -> Dict[str, Any]:
        # returning slot_data so it regens, giving it back in multiworld.re_gen_passthrough
        return slot_data
