import base64
import logging
import os
import random
from dataclasses import dataclass
from typing import List

import aiocache
import aiofiles
import pyz3r
import yaml
from aiohttp.client_exceptions import ClientResponseError
from slugify import slugify
from tenacity import (AsyncRetrying, RetryError, retry_if_exception_type,
                      stop_after_attempt)
from tortoise.exceptions import DoesNotExist

import config
from alttprbot import models
from alttprbot.alttprgen.randomizer import ctjets, mysterydoors
from alttprbot.exceptions import SahasrahBotException
from alttprbot.util.helpers import generate_random_string
from alttprbot.alttprgen.randomizer.alttpr import ALTTPRClient
from alttprbot.alttprgen.randomizer.alttprdoor import AlttprDoor
from alttprbot.alttprgen.randomizer.avianart import AVIANART
from alttprbot.alttprgen.randomizer.sm import SMClient, SMZ3Client


class PresetNotFoundException(SahasrahBotException):
    pass


class AttemptToSaveGlobalPreset(SahasrahBotException):
    pass


class NamespaceNotFound(SahasrahBotException):
    pass


class NoPresetSpecified(SahasrahBotException):
    pass


class WeightsetNotFoundException(SahasrahBotException):
    pass


class InvalidPresetError(SahasrahBotException):
    """A preset's stored text isn't YAML SahasrahBot can read."""


def yaml_problem(err: yaml.YAMLError) -> str:
    """Say where and why YAML failed to parse, in a sentence a person can act on."""
    mark = getattr(err, 'problem_mark', None)
    problem = getattr(err, 'problem', None) or str(err)
    where = f" (line {mark.line + 1}, column {mark.column + 1})" if mark is not None else ""
    return f"{problem}{where}"


def parse_preset_yaml(raw: str, label: str):
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError as err:
        raise InvalidPresetError(
            f"The preset {label} isn't valid YAML, so it can't be used until it's fixed: {yaml_problem(err)}."
        ) from err


@aiocache.cached(ttl=60, cache=aiocache.SimpleMemoryCache)
async def get_global_preset_list(path) -> List[str]:
    return [os.path.splitext(f)[0] for f in os.listdir(path) if f.endswith(".yaml")]


@dataclass
class PresetData:
    randomizer: str
    preset_name: str
    preset_data: dict
    namespace: str | None = None


class SahasrahBotPresetCore():
    randomizer: str = "default"
    preset_data: dict | None = None
    raw: str | None = None
    # Top-level sections an uploaded preset must have before it can be rolled.
    required_sections: tuple[str, ...] = ()

    @property
    def global_preset_path(self) -> str:
        return os.path.join("presets", self.randomizer)

    def __init__(self, preset: str = None):
        self.namespace = None
        self.preset = None
        self.preset_data: dict | None = None

        if preset:
            parsed = preset.lower().split('/')
            if len(parsed) == 1:
                # we have a global preset
                self.namespace = None
                self.preset = preset
            else:
                self.namespace = parsed[0]
                self.preset = parsed[1]

    @classmethod
    async def custom(cls, content, preset_name=None):
        preset = cls(preset_name)
        label = preset_name or "you uploaded"
        data = parse_preset_yaml(content, label)
        if not isinstance(data, dict):
            raise InvalidPresetError(
                f"The preset {label} isn't a SahasrahBot preset: it should be YAML with named sections, "
                f"such as `settings:`."
            )
        missing = [section for section in cls.required_sections if not isinstance(data.get(section), dict)]
        if missing:
            raise InvalidPresetError(
                f"The preset {label} has no `{missing[0]}:` section, so there's nothing to roll. "
                f"See https://sahasrahbot.synack.live/presets.html for how a preset is laid out."
            )
        preset.preset_data = data

        return preset

    @classmethod
    async def custom_from_dict(cls, preset_dict, preset_name=None):
        preset = cls(preset_name)
        preset.preset_data = preset_dict

        return preset

    async def search(self, value: str) -> List[str]:
        preset_files = await self.get_presets()
        return sorted([a for a in preset_files if a.startswith(value.lower())][:25])

    async def get_presets(self, namespace=None) -> list:
        if namespace is None:
            return await get_global_preset_list(self.global_preset_path)

        namespace_data = await models.PresetNamespaces.get_or_none(name=namespace)
        if namespace_data is None:
            raise NamespaceNotFound(f"Could not find namespace {namespace}.")

        presets = await models.Presets.filter(namespace__name=namespace_data.name, randomizer=self.randomizer)
        return [preset.preset_name for preset in presets]

    async def fetch(self) -> PresetData:
        if self.preset is None:
            raise NoPresetSpecified("No preset was specified.")

        if self.namespace is None:
            await self._fetch_global()
        else:
            await self._fetch_namespaced()

        return PresetData(
            randomizer=self.randomizer,
            preset_data=self.preset_data,
            preset_name=self.preset,
            namespace=self.namespace
        )

    async def save(self) -> None:
        if self.preset is None:
            raise NoPresetSpecified("No preset was specified.")

        if self.namespace is None:
            raise AttemptToSaveGlobalPreset("You cannot save a global preset.")

        self.raw = yaml.dump(self.preset_data)
        namespace_data = await models.PresetNamespaces.get(name=self.namespace)

        await models.Presets.update_or_create(randomizer=self.randomizer, preset_name=self.preset,
                                              namespace=namespace_data, defaults={'content': self.raw})

    async def _fetch_global(self):
        basename = os.path.basename(f'{self.preset}.yaml')
        try:
            async with aiofiles.open(os.path.join(self.global_preset_path, basename)) as f:
                self.raw = await f.read()
            self.preset_data = parse_preset_yaml(self.raw, self.preset)
        except FileNotFoundError as err:
            raise PresetNotFoundException(
                f'Could not find preset {self.preset}.  See a list of available presets at https://sahasrahbot.synack.live/presets.html') from err

    async def _fetch_namespaced(self):
        data = await models.Presets.get_or_none(preset_name=self.preset, randomizer=self.randomizer,
                                                namespace__name=self.namespace)

        if data is None:
            raise PresetNotFoundException(f'Could not find preset {self.preset} in namespace {self.namespace}.')

        self.raw = data.content
        self.preset_data = parse_preset_yaml(self.raw, f'{self.namespace}/{self.preset}')


class ALTTPRPreset(SahasrahBotPresetCore):
    randomizer = 'alttpr'
    required_sections = ('settings',)

    async def generate(self, hints=False, nohints=False, spoilers="off", tournament=True, allow_quickswap=False,
                       endpoint_prefix="", branch=None) -> ALTTPRClient:
        if self.preset_data is None:
            await self.fetch()

        settings = self.preset_data['settings']  # pylint: disable=E1136
        doors = self.preset_data.get('doors', False)
        avianart = self.preset_data.get('avianart', False)
        if doors:
            seed = await self._generate_doors(settings, hints, nohints, spoilers, allow_quickswap, branch)
            hash_id = seed.hash
        elif avianart:
            seed = await AVIANART.create(
                preset=settings['preset'],
                race=tournament,
            )
            hash_id = seed.hash_id
        else:
            seed = await self._generate_alttpr(settings, hints, nohints, spoilers, tournament, allow_quickswap,
                                               endpoint_prefix, branch)
            hash_id = seed.hash

        await models.AuditGeneratedGames.create(
            randomizer=self.randomizer,
            hash_id=hash_id,
            permalink=seed.url,
            settings=settings,
            gentype='preset',
            genoption=self.preset,
            customizer=1 if self.preset_data.get('customizer', False) else 0,
            doors=doors,
            avianart=avianart
        )
        return seed

    async def _generate_doors(self, settings, hints, nohints, spoilers, allow_quickswap, branch):
        branch = self.preset_data.get('branch', branch)  # stable, volatile
        _apply_hints(settings, hints, nohints)

        if allow_quickswap:
            settings['quickswap'] = True

        return await AlttprDoor.create(
            settings=settings,
            spoilers=spoilers == "on",
            branch=branch
        )

    async def _generate_alttpr(self, settings, hints, nohints, spoilers, tournament, allow_quickswap,
                               endpoint_prefix, branch):
        branch = self.preset_data.get('branch', branch)  # live, tournament, beeta
        customizer = self.preset_data.get('customizer', False)
        if customizer:
            settings.setdefault('l', {})
            for forced in self.preset_data.get('forced_locations', {}):
                _place_forced_item(settings['l'], forced)

        _apply_hints(settings, hints, nohints)

        settings['tournament'] = tournament
        settings['spoilers'] = spoilers

        if 'allow_quickswap' not in settings:
            settings['allow_quickswap'] = allow_quickswap

        endpoint = endpoint_prefix + ("/api/customizer" if customizer else "/api/randomizer")

        return await ALTTPRClient.generate(
            settings=settings,
            endpoint=endpoint,
            baseurl=ALTTPR_BRANCH_URLS.get(branch, config.ALTTPR_BASEURL),
        )


ALTTPR_BRANCH_URLS = {
    'live': 'https://alttpr.com',
    'beeta': 'https://beeta.alttpr.com',
    'tournament': 'https://tournament.alttpr.com',
}


def _apply_hints(settings, hints, nohints):
    if hints:
        settings['hints'] = 'on'
    elif nohints:
        settings['hints'] = 'off'


def _place_forced_item(placed: dict, forced: dict):
    """Place a customizer preset's forced_locations entry into the placed-items map."""
    for q in range(forced.get('quantity', 1)):
        logging.info("Placing item %s (#%s)", forced['item'], q)
        if random.randint(1, 100) > forced.get('chance', 100):
            continue
        location = random.choice([loc for loc in forced['locations'] if loc not in placed])
        if not placed.get(location, None) and forced.get('override', True):
            placed[location] = forced['item']
            try:
                forced['locations'].remove(location)
            except ValueError:
                continue
        else:
            logging.info(
                "Skipping \"%s\" because it is already populated with \"%s\" and override is true.",
                base64.b64decode(location).decode("utf8"), placed[location])


class ALTTPRMystery(SahasrahBotPresetCore):
    randomizer = 'alttprmystery'

    @property
    def global_preset_path(self) -> str:
        return "presets/alttprmystery"

    async def generate(self, spoilers="off", tournament=True, allow_quickswap=True):
        if self.preset_data is None:
            await self.fetch()

        try:
            async for attempt in AsyncRetrying(stop=stop_after_attempt(5),
                                               retry=retry_if_exception_type(ClientResponseError)):
                with attempt:
                    try:
                        mystery = await mystery_generate(self.preset_data, spoilers=spoilers)

                        if mystery.doors:
                            seed = await AlttprDoor.create(
                                settings=mystery.settings,
                                spoilers=spoilers != "mystery",
                                branch=mystery.branch
                            )
                        else:
                            if mystery.customizer:
                                endpoint = "/api/customizer"
                            else:
                                endpoint = "/api/randomizer"

                            mystery.settings['tournament'] = tournament
                            mystery.settings['allow_quickswap'] = allow_quickswap
                            seed = await ALTTPRClient.generate(settings=mystery.settings, endpoint=endpoint)
                    except:
                        # await models.AuditGeneratedGames.create(
                        #     randomizer='alttpr',
                        #     settings=mystery.settings,
                        #     gentype='mystery failure',
                        #     genoption=self.preset,
                        #     customizer=1 if mystery.customizer else 0,
                        #     doors=mystery.doors
                        # )
                        logging.exception("Failed to generate game, retrying...")
                        raise
        except RetryError as e:
            raise e.last_attempt._exception from e

        await models.AuditGeneratedGames.create(
            randomizer='alttpr',
            hash_id=seed.hash,
            permalink=seed.url,
            settings=mystery.settings,
            gentype='mystery',
            genoption=self.preset,
            customizer=1 if mystery.customizer else 0,
            doors=mystery.doors
        )

        mystery.seed = seed
        return mystery

    async def generate_test_game(self):
        if self.preset_data is None:
            await self.fetch()

        mystery = await mystery_generate(weights=self.preset_data)

        return mystery


class SMPreset(SahasrahBotPresetCore):
    randomizer = 'sm'
    required_sections = ('settings',)
    randomizer_class = SMClient
    spoiler_key: str | None = None
    seed: SMClient | None = None

    async def generate(self, tournament=True, spoilers=False):
        if self.preset_data is None:
            await self.fetch()

        settings = self.preset_data['settings']  # pylint: disable=E1136
        settings['race'] = "true" if tournament else "false"

        if spoilers:
            if self.spoiler_key is None:
                self.spoiler_key = generate_random_string(20)

            settings['spoilerKey'] = self.spoiler_key

        self.seed = await self.randomizer_class.create(
            settings=settings,
            baseurl=self.baseurl
        )

        await models.AuditGeneratedGames.create(
            randomizer=self.randomizer,
            hash_id=self.hash_id,
            permalink=self.seed.url,
            settings=settings,
            gentype='preset',
            genoption=self.preset,
            customizer=0
        )
        return self.seed

    @property
    def hash_id(self):
        if self.seed is None:
            return None
        return self.seed.slug_id

    @property
    def guid(self):
        if self.seed is None:
            return None
        return self.seed.data['guid']

    @property
    def baseurl(self):
        if release := self.preset_data.get('release', None):
            return f"https://{release}.sm.samus.link"

        return "https://sm.samus.link"

    # I hate this, this should actually be a property of the seed
    def spoiler_url(self, use_yaml=True):
        if self.seed is None:
            raise RuntimeError("Seed has not been generated.")
        if self.spoiler_key is None:
            return None
        if self.hash_id is None:
            raise RuntimeError("Hash ID is not set.")
        return f"{self.seed.baseurl}/api/spoiler/{self.guid}?key={self.spoiler_key}&yaml={str(use_yaml)}"


class SMZ3Preset(SMPreset):
    randomizer = 'smz3'
    randomizer_class = SMZ3Client

    @property
    def baseurl(self):
        if release := self.preset_data.get('release', None):
            return f"https://{release}.samus.link"

        return "https://samus.link"


class CTJetsPreset(SahasrahBotPresetCore):
    randomizer = 'ctjets'

    async def generate(self):
        if self.preset_data is None:
            await self.fetch()

        settings = self.preset_data['settings']  # pylint: disable=E1136
        seed_uri = await ctjets.roll_ctjets(settings, version=self.preset_data.get('version', '3_1_0'))

        await models.AuditGeneratedGames.create(
            randomizer=self.randomizer,
            hash_id=None,
            permalink=seed_uri,
            settings=settings,
            gentype='preset',
            genoption=self.preset,
            customizer=0
        )
        return seed_uri


async def mystery_generate(weights, spoilers="mystery"):
    if 'preset' in weights:
        rolledpreset = pyz3r.mystery.get_random_option(weights['preset'])
        if rolledpreset == 'none':
            return mysterydoors.generate_doors_mystery(weights=weights,
                                                       spoilers=spoilers)  # pylint: disable=unbalanced-tuple-unpacking
        else:
            data = ALTTPRPreset(rolledpreset)
            await data.fetch()
            settings = data.preset_data['settings']
            customizer = data.preset_data.get('customizer', False)
            doors = data.preset_data.get('doors', False)
            settings.pop('name', None)
            settings.pop('notes', None)
            settings['spoilers'] = spoilers
            custom_instructions = pyz3r.mystery.get_random_option(weights.get('custom_instructions', None))

            return mysterydoors.AlttprMystery(
                weights=weights,
                settings=settings,
                customizer=customizer,
                doors=doors,
                custom_instructions=custom_instructions
            )
    else:
        return mysterydoors.generate_doors_mystery(weights=weights,
                                                   spoilers=spoilers)  # pylint: disable=unbalanced-tuple-unpacking


async def create_or_retrieve_namespace(discord_user_id, discord_user_name):
    tempnamespaceslug = slugify(discord_user_name, max_length=20)
    try:
        namespace, _ = await models.PresetNamespaces.get_or_create(discord_user_id=discord_user_id,
                                                                   defaults={'name': tempnamespaceslug})
    except DoesNotExist:
        tempnamespaceslug = tempnamespaceslug + str(random.randint(0, 99))
        namespace, _ = await models.PresetNamespaces.get_or_create(discord_user_id=discord_user_id,
                                                                   defaults={'name': tempnamespaceslug})

    await namespace.fetch_related('collaborators')
    return namespace


def is_namespace_owner(user, namespace: models.PresetNamespaces):
    if namespace.discord_user_id == user.id:
        return True

    # collaborators needs to be fetched by the caller first
    if user.id in [x.discord_user_id for x in namespace.collaborators]:
        return True

    if user.id == 185198185990324225:
        return True

    return False


PRESET_CLASS_MAPPING = {
    'alttpr': ALTTPRPreset,
    'alttprmystery': ALTTPRMystery,
    'ctjets': CTJetsPreset,
    'smz3': SMZ3Preset,
    'sm': SMPreset
}
