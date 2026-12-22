from __future__ import annotations
import asyncio
import logging
import config
from datetime import datetime, timezone
import discord
from discord import app_commands
from discord.ext import commands
from services import livery_service as service
from services.display_name_service import prune_display_name
from services.permission_service import configured_role_ids, member_is_admin

log=logging.getLogger(__name__)


def has_livery_staff_access(member):
    if not isinstance(member, discord.Member):
        return False
    artist_roles = configured_role_ids(getattr(config, 'LIVERY_ARTIST_ROLE_IDS', []))
    return member_is_admin(member) or any(role.id in artist_roles for role in member.roles)


def livery_access_error(member):
    if not isinstance(member, discord.Member):
        return 'Use /livery in the server.'
    if has_livery_staff_access(member):
        return None
    minimum = str(getattr(config, 'LIVERY_MIN_RANK', 'ENS')).strip()
    ranks = list(config.RANK_ROLES)
    minimum_index = next((index for index, rank in enumerate(ranks)
                          if str(rank['rank']).strip().casefold() == minimum.casefold()), None)
    if minimum_index is None:
        log.error('LIVERY_MIN_RANK %r is missing from RANK_ROLES.', minimum)
        return 'Livery access is not configured correctly. Please contact an admin.'
    role_ids = {role.id for role in member.roles}
    if any(int(rank['role_id']) in role_ids for rank in ranks[minimum_index:]):
        return None
    return f'You need the {minimum} rank or higher to use /livery.'


def safe(value,limit=80):
    return ' '.join(str(value or '').replace('`','').split())[:limit]


def livery_color(row):
    if row.get('new_artwork') or row.get('status') in {'pending', 'unassigned'}:
        return '\x1b[33m'
    if row.get('pending_request') or row.get('pending_updates'):
        return '\x1b[31m'
    return '\x1b[32m' if row.get('livery_status', row.get('status')) == 'current' else '\x1b[31m'


def add_pending_updates(embed, row):
    for request in row.get('pending_updates', []):
        lines = [f"**{label}:** {safe(value, 150)}" for label, value in request['fields']]
        if request['notes']:
            lines.append(f"**Notes:** {safe(request['notes'], 1500)}")
        text = '\n'.join(lines) or 'Artwork update requested.'
        for offset in range(0, len(text), 1000):
            name = f"Requested Update #{request['id']}" + (' (continued)' if offset else '')
            embed.add_field(name=name, value=text[offset:offset + 1000], inline=False)


def add_saved_livery_details(embed, row):
    second = safe(row['second_name']) or 'None'
    if row.get('second_status'):
        second += f" ({safe(row['second_status'])})"
    embed.add_field(name='Saved Livery Details', value='\n'.join((
        f"**EWO/WSO/Gunner:** {second}",
        f"**Chief:** {safe(row['crew_chief'], 150) or 'Not set'}",
        f"**City, State:** {safe(row['origin'], 150) or 'Not set'}",
    )), inline=False)
    embed.add_field(name='Saved Notes', value=(row['livery_notes'] or 'None')[:1000], inline=False)



def squadron_emoji(designation):
    try:
        value=service.load_squadron_emojis().get(designation,'')
    except (ValueError,OSError):
        log.warning('Invalid squadron emoji JSON; no emoji displayed.',exc_info=True)
        return None
    if value is None or value=='':return None
    text=str(value).strip()
    if text.isdigit() and 0<int(text)<2**64:
        return discord.PartialEmoji(name=designation.replace('-','_'),id=int(text))
    # Full Discord emoji mentions are also accepted, including animated emoji.
    emoji=discord.PartialEmoji.from_str(text)
    if emoji.id:return emoji
    log.warning('Invalid custom emoji ID for squadron %s; leaving it blank.',designation)
    return None


def listing(rows,index,line):
    if not rows:return 'No records.'
    start=max(0,min(index-6,len(rows)-13))
    return '\n'.join(('> ' if n==index else '  ')+line(r) for n,r in enumerate(rows[start:start+13],start))


class OwnerView(discord.ui.View):
    def __init__(self,owner,*,admin=False):
        super().__init__(timeout=900);self.owner=owner;self.admin=admin

    async def interaction_check(self,i):
        if i.user.id!=self.owner or (self.admin and not has_livery_staff_access(i.user)):
            await i.response.send_message('These controls are not available to you.',ephemeral=True);return False
        error = livery_access_error(i.user)
        if error:
            await i.response.send_message(error, ephemeral=True)
            return False
        return True

    async def on_error(self,i,error,item):
        log.error('Livery interaction failed',exc_info=(type(error),error,error.__traceback__))
        text=str(error) if isinstance(error,ValueError) else 'Could not complete that action. Try again or contact an admin.'
        if i.response.is_done():await i.followup.send(text,ephemeral=True)
        else:await i.response.send_message(text,ephemeral=True)


class LiveryView(OwnerView):
    def __init__(self,owner,*,index=0,admin=False):
        super().__init__(owner);self.rows=service.personal_liveries(owner);self.index=index%len(self.rows) if self.rows else 0
        self.up.disabled=self.down.disabled=len(self.rows)<2
        self.request_update.disabled=not self.rows or self.rows[self.index]['id'] is None
        if not admin:self.remove_item(self.admin_panel)

    def embed(self):
        def line(r):
            color=livery_color(r)
            return color+f"{safe(r['designation'],14):14} {safe(r['airframe'],12):12} {safe(r['modex'],8):8}"+'\x1b[0m'
        text=listing(self.rows,self.index,line)
        e=discord.Embed(title='Your Liveries',description='```ansi\nSquadron       Airframe     Modex\n'+text+'\n```')
        e.set_footer(text=f'{len(self.rows)} liveries/requests • Green: up to date • Yellow: new/unassigned • Red: needs updated')
        if self.rows and self.rows[self.index]['id'] is not None:
            add_saved_livery_details(e, self.rows[self.index])
            add_pending_updates(e, self.rows[self.index])
        return e

    async def refresh(self,i):
        view=LiveryView(self.owner,index=self.index,admin=has_livery_staff_access(i.user))
        await i.response.edit_message(embed=view.embed(),view=view)

    @discord.ui.button(label='Up',style=discord.ButtonStyle.primary,row=0)
    async def up(self,i,b):
        self.index=(self.index-1)%len(self.rows);await self.refresh(i)

    @discord.ui.button(label='Down',style=discord.ButtonStyle.primary,row=0)
    async def down(self,i,b):
        self.index=(self.index+1)%len(self.rows);await self.refresh(i)

    @discord.ui.button(label='Request Update',style=discord.ButtonStyle.primary,row=1)
    async def request_update(self,i,b):
        await i.response.send_modal(UpdateModal(self.owner,self.rows[self.index]['id']))

    @discord.ui.button(label='Request New',style=discord.ButtonStyle.success,row=1)
    async def request_new(self,i,b):
        choices=service.request_options()
        if not choices:
            await i.response.send_message('No active squadron/airframe choices are configured yet.',ephemeral=True);return
        if len(choices)>25:
            await i.response.send_message('More than 25 choices are configured; an admin must narrow the request list.',ephemeral=True);return
        await i.response.send_modal(NewRequestModal(self.owner,choices))

    @discord.ui.button(label='Admin Panel',style=discord.ButtonStyle.secondary,row=2)
    async def admin_panel(self,i,b):
        if not has_livery_staff_access(i.user):
            await i.response.send_message('The livery Admin Panel requires an Airboss admin or configured livery artist role.', ephemeral=True)
            return
        view=AdminView(self.owner)
        await i.response.edit_message(embed=view.embed(),view=view)

    @discord.ui.button(label='Refresh',style=discord.ButtonStyle.secondary,row=2)
    async def refresh_button(self,i,b):
        await i.response.defer()
        view=LiveryView(self.owner,index=self.index,admin=has_livery_staff_access(i.user))
        await i.edit_original_response(embed=view.embed(),view=view)


class OwnerModal(discord.ui.Modal):
    def __init__(self,owner,title,*,admin=False):
        super().__init__(title=title,timeout=600);self.owner=owner;self.admin=admin

    async def interaction_check(self,i):
        if i.user.id!=self.owner or (self.admin and not has_livery_staff_access(i.user)):
            await i.response.send_message('This form is not available to you.',ephemeral=True);return False
        error = livery_access_error(i.user)
        if error:
            await i.response.send_message(error, ephemeral=True)
            return False
        return True

    async def on_error(self,i,error):
        log.error('Livery form failed',exc_info=(type(error),error,error.__traceback__))
        text=str(error) if isinstance(error,ValueError) else 'Could not save the request. Try again or contact an admin.'
        if i.response.is_done():await i.followup.send(text,ephemeral=True)
        else:await i.response.send_message(text,ephemeral=True)


class UpdateModal(OwnerModal):
    def __init__(self,owner,livery_id):
        super().__init__(owner,'Request Livery Update');self.livery_id=livery_id
        self.record=service.owned_livery(livery_id,owner)
        self.second=None
        if self.record['multi_crew']:
            defaults=[discord.Object(id=int(self.record['second_crew_discord_id']))] if self.record['second_crew_discord_id'] else []
            self.second=discord.ui.UserSelect(placeholder='Optional WSO/Gunner',required=False,min_values=0,max_values=1,default_values=defaults)
            self.add_item(discord.ui.Label(text='WSO/Gunner',description='Select a replacement or clear the selection to remove the WSO/Gunner.',component=self.second))
        self.chief=discord.ui.TextInput(label='Crew Chief',default=self.record['crew_chief'] or '',required=False,max_length=150,
                                       placeholder='Name to put on the landing gear')
        self.origin=discord.ui.TextInput(label='City / State',default=self.record['origin'] or '',required=False,max_length=150,
                                        placeholder='Hometown, origin, or favorite place')
        self.notes=discord.ui.TextInput(label='Additional Notes',style=discord.TextStyle.paragraph,max_length=1500,required=False,
                                       placeholder='What needs updating? Special requests are not guaranteed.')
        for item in [self.chief,self.origin,self.notes]:self.add_item(item)

    async def on_submit(self,i):
        changes=dict(crew_chief=self.chief.value.strip() or None,origin=self.origin.value.strip() or None)
        if self.second is not None:
            changes['second_crew_discord_id']=str(self.second.values[0].id) if self.second.values else None
        rid=service.create_request(self.owner,livery_id=self.livery_id,notes=self.notes.value,changes=changes)
        rows = service.personal_liveries(self.owner)
        index = next((n for n, row in enumerate(rows) if row['id'] == self.livery_id), 0)
        view=LiveryView(self.owner,index=index,admin=has_livery_staff_access(i.user))
        await i.response.edit_message(content=f'Update request #{rid} submitted.',embed=view.embed(),view=view)


class NewRequestModal(OwnerModal):
    def __init__(self,owner,choices):
        super().__init__(owner,'Request New Livery');self.choices=choices
        self.choice=discord.ui.Select(placeholder='Select squadron and airframe',options=[discord.SelectOption(
            label=f"{r['designation']} / {r['airframe']}"[:100],value=str(n),emoji=squadron_emoji(r['designation']),description='Multi-crew' if r['multi_crew'] else 'Single crew') for n,r in enumerate(choices)],required=True)
        self.add_item(discord.ui.Label(text='Squadron / Airframe',component=self.choice))
        self.second=discord.ui.UserSelect(placeholder='Optional WSO/Gunner',required=False,min_values=0,max_values=1)
        self.add_item(discord.ui.Label(text='WSO/Gunner',description='Optional. Ignored for single-crew aircraft.',component=self.second))
        self.chief=discord.ui.TextInput(placeholder='Name to put on the landing gear',max_length=150,required=True)
        self.origin=discord.ui.TextInput(placeholder='Hometown, origin, or favorite place',max_length=150,required=False)
        self.notes=discord.ui.TextInput(placeholder='Special requests',style=discord.TextStyle.paragraph,max_length=1500,required=False)
        self.add_item(discord.ui.Label(text='Crew Chief',
            description='Landing gear name. It can be anyone: someone you know IRL, a CAW8 member, or even a pet.',component=self.chief))
        self.add_item(discord.ui.Label(text='City / State',description='Hometown, origin, or favorite place.',component=self.origin))
        self.add_item(discord.ui.Label(text='Additional Notes',description='Special requests. Not all requests will be granted.',component=self.notes))

    async def on_submit(self,i):
        choice=self.choices[int(self.choice.values[0])]
        rid=service.create_request(self.owner,squadron_id=choice['id'],airframe=choice['airframe'],
            second_crew_id=self.second.values[0].id if self.second.values else None,
            crew_chief=self.chief.value.strip(),origin=self.origin.value.strip(),notes=self.notes.value)
        view=LiveryView(self.owner,admin=has_livery_staff_access(i.user))
        await i.response.edit_message(content=f'New livery request #{rid} submitted.',embed=view.embed(),view=view)


def add_request_breakdown(e, r):
    details=[('Display name',r['display_name']),('Squadron',r['designation']),
             ('Airframe',r['airframe']),('Modex',r['modex'] or 'Not assigned'),
             ('Bureau number',r['bureau_number'] or 'Not set'),
             ('Safety S (total)',r['safety_s_total']),('Golden Wrench (total)',r['golden_wrench_total']),
             ('Number of attends',r['attends']),('EWO',r['ewo_display_name']),
             ('Chief',r['crew_chief'] or 'Not set'),('City, State',r['origin'] or 'Not set')]
    emoji = squadron_emoji(r['designation']) if r['designation'] else None
    e.add_field(name=f"Request #{r['id']}", value='\n'.join(
        f"**{label}:** " + (f'{emoji} ' if label == 'Squadron' and emoji else '') +
        (safe(value) if value else '0') for label, value in details
    ), inline=False)
    # Automatic request notes repeat the scan reasons shown below.
    if r['source'] != 'automatic':
        notes=str(r['notes'] or 'None').replace('`','')
        for n in range(0,len(notes),1000):
            e.add_field(name='Notes' if n==0 else 'Notes (continued)',value=notes[n:n+1000],inline=False)
    add_pending_updates(e, r)
    point_lines = []
    for reason in r['point_breakdown']:
        member = f" · {safe(reason['member_name'], 40)}" if reason['member_name'] else ''
        detail = safe(reason['detail'], 150)
        point_lines.append(f"+{reason['points']} · {detail}{member}")
    if not point_lines:
        point_lines.append('No scored changes.')
    total = f"**Total: {r['score']} points**"
    breakdown = '\n'.join(point_lines)
    # Leave room for the total even when many tracked awards share a slot.
    if len(breakdown) > 1000 - len(total):
        limit = 999 - len(total) - len('\nMore scored changes…')
        breakdown = breakdown[:limit].rsplit('\n', 1)[0] + '\nMore scored changes…'
    e.add_field(name='Point Breakdown', value=f'{breakdown}\n{total}', inline=False)


class AdminView(OwnerView):
    def __init__(self,owner,index=0,request_id=None,*,filters=None):
        super().__init__(owner,admin=True)
        self.filters=frozenset({'new','update'} if filters is None else filters)
        types = self.filters & {'new', 'update'}
        squads = {value for value in self.filters if value.startswith('squadron:')}
        self.rows=[r for r in service.admin_requests()
                   if (not types or r['request_type'] in types)
                   and (not squads or f"squadron:{r['filter_squadron_id']}" in squads)]
        squadrons = {row['id']: row['designation'] for row in service.squadrons()}
        self.filter_menu.options = [
            discord.SelectOption(label=label, value=value, default=value in self.filters)
            for label, value in [('New', 'new'), ('Update', 'update')]
        ] + [
            discord.SelectOption(label=name, value=f'squadron:{squadron_id}',
                                 emoji=squadron_emoji(name), default=f'squadron:{squadron_id}' in self.filters)
            for squadron_id, name in squadrons.items()
        ]
        self.filter_menu.max_values = len(self.filter_menu.options)
        self.index=index%len(self.rows) if self.rows else 0
        if request_id is not None:
            self.index=next((n for n,r in enumerate(self.rows) if r['id']==request_id),self.index)
        self.up.disabled=self.down.disabled=len(self.rows)<2
        self.pg_up.disabled=self.pg_down.disabled=len(self.rows)<=10
        self.action.disabled=not self.rows
        if self.rows:self.action.label='Update' if self.rows[self.index]['livery_id'] else 'Assign'

    def embed(self):
        start=(self.index//10)*10
        text='\n'.join(('> ' if n==self.index else '  ')+
            ('\x1b[31m' if r['request_type'] == 'new' else livery_color(r)) + f"{safe(r['modex'],6) or '-':6} "
            f"{safe(prune_display_name(r['display_name']),32):32} {r['score']}\x1b[0m"
            for n,r in enumerate(self.rows[start:start+10],start)) or 'No matching requests.'
        e=discord.Embed(title='Livery Admin Panel',description='```ansi\n  Modex  Display_name                     Points\n'+text+'\n```')
        e.set_footer(text=f"Page {self.index//10+1}/{max(1,(len(self.rows)+9)//10)} • {len(self.rows)} requests • Highest scores first\nGreen: up to date • Yellow: unassigned • Red: new artwork / needs updated")
        if self.rows:
            r=self.rows[self.index]
            add_request_breakdown(e, r)
        return e

    async def refresh(self,i,request_id=None):
        view=AdminView(self.owner,self.index,request_id=request_id,filters=self.filters)
        await i.response.edit_message(content=None,embed=view.embed(),view=view)

    @discord.ui.select(placeholder='Filter by New / Update and Squadron',min_values=0,max_values=2,row=0,options=[
        discord.SelectOption(label='New',value='new',default=True),
        discord.SelectOption(label='Update',value='update',default=True),
    ])
    async def filter_menu(self,i,select):
        self.filters=frozenset(select.values);self.index=0
        await self.refresh(i)

    @discord.ui.button(label='Pg Up',style=discord.ButtonStyle.secondary,row=1)
    async def pg_up(self,i,b):
        page=(self.index//10-1)%((len(self.rows)+9)//10)
        self.index=min(page*10+self.index%10,len(self.rows)-1);await self.refresh(i)

    @discord.ui.button(label='Up',style=discord.ButtonStyle.secondary,row=1)
    async def up(self,i,b):
        self.index=(self.index-1)%len(self.rows);await self.refresh(i)

    @discord.ui.button(label='Back',style=discord.ButtonStyle.secondary,row=1)
    async def back(self,i,b):
        view=LiveryView(self.owner,admin=True)
        await i.response.edit_message(content=None,embed=view.embed(),view=view)

    @discord.ui.button(label='Down',style=discord.ButtonStyle.secondary,row=1)
    async def down(self,i,b):
        self.index=(self.index+1)%len(self.rows);await self.refresh(i)

    @discord.ui.button(label='Pg Down',style=discord.ButtonStyle.secondary,row=1)
    async def pg_down(self,i,b):
        page=(self.index//10+1)%((len(self.rows)+9)//10)
        self.index=min(page*10+self.index%10,len(self.rows)-1);await self.refresh(i)

    @discord.ui.button(label='Assign',style=discord.ButtonStyle.success,row=2)
    async def action(self,i,b):
        r=self.rows[self.index]
        if not r['livery_id']:
            choices=service.assignment_options(r['id'])
            if not choices:
                raise ValueError('No squadron/airframe slots have been configured.')
            if len(choices)>25:
                view=AssignmentPages(self.owner,r['id'],choices,filters=self.filters)
                await i.response.edit_message(embed=view.embed(),view=view)
            else:
                await i.response.send_modal(AssignModal(self.owner,r['id'],choices,filters=self.filters))
        else:
            view=ConfirmUpdateView(self.owner,r,filters=self.filters)
            await i.response.edit_message(embed=view.embed(),view=view)

    @discord.ui.button(label='Squadrons',style=discord.ButtonStyle.secondary,row=2)
    async def squads(self,i,b):
        view=SquadronView(self.owner)
        await i.response.edit_message(content=None,embed=view.embed(),view=view)

    @discord.ui.button(label='Scan for Updates',style=discord.ButtonStyle.primary,row=2)
    async def scan(self,i,b):
        selected=self.rows[self.index]['id'] if self.rows else None
        await i.response.defer()
        result=await asyncio.to_thread(service.scan_for_updates)
        view=AdminView(self.owner,self.index,request_id=selected,filters=self.filters)
        await i.edit_original_response(content=(f"Scanned {result['scanned']} MODEX slots. "
            f"Initialized {result['initialized']} snapshots; {result['flagged']} slots need updates."),
            embed=view.embed(),view=view)


class ConfirmUpdateView(OwnerView):
    def __init__(self,owner,request,*,filters=None):
        super().__init__(owner,admin=True);self.request=request;self.filters=filters

    def embed(self):
        r=self.request
        e = discord.Embed(title='Confirm Livery Updated',description=(
            f"Have you applied this request to **{safe(r['display_name'])}**'s "
            f"**{safe(r['designation'])} / {safe(r['airframe'])} / MODEX {safe(r['modex'])}** livery?\n\n"
            'Confirming saves the current crew details as this slot’s artwork snapshot and resolves its scan findings. Other member requests stay open.'))
        add_request_breakdown(e, r)
        return e

    @discord.ui.button(label='Confirm Updated',style=discord.ButtonStyle.success)
    async def confirm(self,i,b):
        r=self.request
        service.mark_current(r['id'],i.user.id,r['completion_token'])
        view=AdminView(self.owner,filters=self.filters)
        await i.response.edit_message(content='Livery update recorded.',embed=view.embed(),view=view)

    @discord.ui.button(label='Back',style=discord.ButtonStyle.secondary)
    async def back(self,i,b):
        view=AdminView(self.owner,request_id=self.request['id'],filters=self.filters)
        await i.response.edit_message(embed=view.embed(),view=view)


class AssignModal(OwnerModal):
    def __init__(self,owner,request_id,choices,*,filters=None):
        super().__init__(owner,'Assign Livery',admin=True)
        self.request_id=request_id;self.choices=choices;self.filters=filters
        self.choice=discord.ui.Select(placeholder='Select a squadron / airframe',required=True,options=[discord.SelectOption(
            label=f"{'⭐ ' if r['requested'] else ''}{r['designation']} / {r['airframe']}{' — FULL' if not r['free_count'] else ''}{' — INACTIVE' if not r['active'] else ''}"[:100],
            value=str(n),emoji=squadron_emoji(r['designation']),
            description=f"{r['free_count']} free slots"+(' • requested choice' if r['requested'] else ''),
        ) for n,r in enumerate(choices)])
        self.add_item(discord.ui.Label(text='Squadron / Airframe',component=self.choice,
            description='⭐ Requested choice. FULL opens the replacement picker. Inactive choices are unavailable.'))

    async def on_submit(self,i):
        row=self.choices[int(self.choice.values[0])]
        try:
            slot=service.assign_request(self.request_id,row['id'],row['airframe'],i.user.id)
        except service.NoFreeLiverySlot:
            await i.response.defer()
            requester, candidates = await asyncio.to_thread(
                service.replacement_candidates, self.request_id, row['id'], row['airframe'])
            if not candidates:
                raise ValueError('There are no occupied slots to replace. Go back and choose a squadron and airframe.')
            view = ReplacementPicker(self.owner, self.request_id, row, requester, candidates, filters=self.filters)
            await i.edit_original_response(content=None, embed=view.embed(), view=view)
            return
        view=AdminView(self.owner,request_id=self.request_id,filters=self.filters)
        await i.response.edit_message(content=f"Assigned MODEX {slot['modex']}. Use Update after completing the artwork.",embed=view.embed(),view=view)


class ReplacementPicker(OwnerView):
    page_size = 10

    def __init__(self, owner, request_id, choice, requester, candidates, *, filters, page=0):
        super().__init__(owner, admin=True)
        self.request_id = request_id
        self.choice = choice
        self.requester = requester
        self.candidates = candidates
        self.filters = filters
        self.page = page
        self.pages = (len(candidates) + self.page_size - 1) // self.page_size
        start = page * self.page_size
        self.rows = candidates[start:start + self.page_size]
        self.pick.options = [
            discord.SelectOption(label=f"MODEX {row['modex']} · {safe(row['crew'][0]['name'], 65)}",
                                 value=str(index), description=f"Last crew op: {last_attend_text(row['last_op'])}")
            for index, row in enumerate(self.rows)
        ]
        self.previous.disabled = page == 0
        self.next.disabled = page + 1 >= self.pages

    def embed(self):
        e = discord.Embed(
            title=f"Replace a MODEX · {safe(self.choice['designation'])} / {safe(self.choice['airframe'])}",
            description=(f"Assigning **{safe(self.requester)}**. Slots are ordered by their crew’s most recent "
                         "completed op, oldest first. Slots with no recorded op appear first."))
        e.set_footer(text=f'Page {self.page + 1}/{self.pages} • {len(self.candidates)} occupied slots')
        return e

    @discord.ui.select(placeholder='Choose a MODEX to replace', row=0)
    async def pick(self, i, select):
        view = ConfirmReplacement(self, self.rows[int(select.values[0])])
        await i.response.edit_message(embed=view.embed(), view=view)

    async def show_page(self, i, page):
        view = ReplacementPicker(self.owner, self.request_id, self.choice, self.requester,
                                 self.candidates, filters=self.filters, page=page)
        await i.response.edit_message(embed=view.embed(), view=view)

    @discord.ui.button(label='Previous', style=discord.ButtonStyle.secondary, row=1)
    async def previous(self, i, b):
        await self.show_page(i, self.page - 1)

    @discord.ui.button(label='Next', style=discord.ButtonStyle.secondary, row=1)
    async def next(self, i, b):
        await self.show_page(i, self.page + 1)

    @discord.ui.button(label='Back to Requests', style=discord.ButtonStyle.secondary, row=1)
    async def back(self, i, b):
        view = AdminView(self.owner, request_id=self.request_id, filters=self.filters)
        await i.response.edit_message(content=None, embed=view.embed(), view=view)


class ConfirmReplacement(OwnerView):
    def __init__(self, picker, candidate):
        super().__init__(picker.owner, admin=True)
        self.picker = picker
        self.candidate = candidate

    def embed(self):
        crew = '\n'.join(
            f"**{member['role']}** · {safe(member['name'])} · Last op {last_attend_text(member['last_op'])}"
            for member in self.candidate['crew']
        )
        return discord.Embed(
            title=f"Replace MODEX {self.candidate['modex']}",
            description=(f"Assign this slot to **{safe(self.picker.requester)}**?\n\n{crew}\n\n"
                         "Confirming removes the listed crew, cancels their open requests for this slot, "
                         "and puts the new artwork in progress."),
            color=discord.Color.red())

    @discord.ui.button(label='Confirm Replacement', style=discord.ButtonStyle.danger)
    async def confirm(self, i, b):
        picker = self.picker
        slot = service.replace_assignment(picker.request_id, picker.choice['id'], picker.choice['airframe'],
                                          self.candidate, i.user.id)
        view = AdminView(self.owner, request_id=picker.request_id, filters=picker.filters)
        await i.response.edit_message(content=f"Reassigned MODEX {slot['modex']}. Use Update after completing the artwork.",
                                      embed=view.embed(), view=view)

    @discord.ui.button(label='Back', style=discord.ButtonStyle.secondary)
    async def back(self, i, b):
        await self.picker.show_page(i, self.picker.page)


class AssignmentPages(OwnerView):
    """Keep every assignment choice reachable when there are more than 25."""
    def __init__(self,owner,request_id,choices,page=0,*,filters=None):
        super().__init__(owner,admin=True)
        self.request_id=request_id;self.choices=choices;self.filters=filters;self.page=page
        self.pages=(len(choices)+24)//25

    def embed(self):
        return discord.Embed(title='Assignment Choices',description=f'Choice page {self.page+1}/{self.pages}. Open the selector for this page.')

    @discord.ui.button(label='Open Selector',style=discord.ButtonStyle.primary)
    async def open(self,i,b):
        await i.response.send_modal(AssignModal(self.owner,self.request_id,self.choices[self.page*25:(self.page+1)*25],filters=self.filters))

    @discord.ui.button(label='Previous Page',style=discord.ButtonStyle.secondary)
    async def previous(self,i,b):
        self.page=(self.page-1)%self.pages
        await i.response.edit_message(embed=self.embed(),view=self)

    @discord.ui.button(label='Next Page',style=discord.ButtonStyle.secondary)
    async def next(self,i,b):
        self.page=(self.page+1)%self.pages
        await i.response.edit_message(embed=self.embed(),view=self)

    @discord.ui.button(label='Back',style=discord.ButtonStyle.secondary)
    async def back(self,i,b):
        view=AdminView(self.owner,request_id=self.request_id,filters=self.filters)
        await i.response.edit_message(embed=view.embed(),view=view)


class SquadronView(OwnerView):
    def __init__(self,owner,index=0):
        super().__init__(owner,admin=True);self.rows=service.squadrons();self.index=index%len(self.rows) if self.rows else 0
        self.up.disabled=self.down.disabled=len(self.rows)<2
        self.toggle.disabled=self.inspect.disabled=not self.rows
        if self.rows:self.toggle.label='Deactivate' if self.rows[self.index]['active'] else 'Activate'

    def embed(self):
        def line(r):
            color='\x1b[32m' if r['active'] else '\x1b[31m'
            return color+f"{safe(r['designation'],14):14} {safe(r['airframe'],12):12} {safe(r['modex_range'],26):26}"+'\x1b[0m'
        text=listing(self.rows,self.index,line)
        e = discord.Embed(title='Livery Squadrons',description='```ansi\nSquadron       Airframe     MODEX range\n'+text+'\n```\nGreen = active. Red = inactive. Activation applies to the whole squadron.')
        if self.rows:
            selected = self.rows[self.index]
            counts = service.squadron_summary(selected['id'])
            e.add_field(name=f"{safe(selected['designation'])} Details", value='\n'.join((
                f"**Available Modex Slots:** {counts['available']}/{counts['total']}",
                f"**Active Members:** {counts['active']}",
                f"**Retired Members:** {counts['retired']}",
                f"**Updates:** {counts['updates']}",
                f"**New:** {counts['new']}",
            )), inline=False)
        return e

    async def refresh(self,i):
        view=SquadronView(self.owner,self.index)
        await i.response.edit_message(content=None,embed=view.embed(),view=view)

    @discord.ui.button(label='Up',style=discord.ButtonStyle.primary,row=0)
    async def up(self,i,b):self.index=(self.index-1)%len(self.rows);await self.refresh(i)

    @discord.ui.button(label='Back',style=discord.ButtonStyle.secondary,row=0)
    async def back(self,i,b):
        view=AdminView(self.owner);await i.response.edit_message(embed=view.embed(),view=view)

    @discord.ui.button(label='Down',style=discord.ButtonStyle.primary,row=0)
    async def down(self,i,b):self.index=(self.index+1)%len(self.rows);await self.refresh(i)

    @discord.ui.button(label='Deactivate',style=discord.ButtonStyle.secondary,row=1)
    async def toggle(self,i,b):service.toggle_squadron(self.rows[self.index]['id']);await self.refresh(i)

    @discord.ui.button(label='Inspect',style=discord.ButtonStyle.primary,row=1)
    async def inspect(self,i,b):
        view=SquadronInspectView(self.owner,self.rows[self.index]['id'],back_index=self.index,airframe=self.rows[self.index]['airframe'])
        await i.response.edit_message(content=None,embed=view.embed(),view=view)

    @discord.ui.button(label='Create Squadron',style=discord.ButtonStyle.success,row=1)
    async def create(self,i,b):await i.response.send_modal(SquadronModal(self.owner))


class SquadronModal(OwnerModal):
    def __init__(self,owner):
        super().__init__(owner,'Create Squadron / Airframe Range',admin=True)
        self.designation=discord.ui.TextInput(label='Designation',max_length=40,
            placeholder='Existing designation adds another non-overlapping range')
        self.modex_range=discord.ui.TextInput(label='MODEX Range',max_length=30,placeholder='Example: 100-199')
        names=service.configured_airframes()
        if not names or len(names)>25:raise ValueError('Configure between 1 and 25 unique AIRCRAFT_OPTIONS in config.py.')
        self.airframe=discord.ui.Select(placeholder='Select airframe',required=True,
            options=[discord.SelectOption(label=n[:100],value=n) for n in names])
        self.multi=discord.ui.Select(placeholder='Multi-crew?',required=True,
            options=[discord.SelectOption(label='No',value='0'),discord.SelectOption(label='Yes',value='1')])
        self.notes=discord.ui.TextInput(label='Notes',required=False,style=discord.TextStyle.paragraph,max_length=1000)
        self.add_item(self.designation);self.add_item(self.modex_range)
        self.add_item(discord.ui.Label(text='Airframe',component=self.airframe))
        self.add_item(discord.ui.Label(text='Multi Crew',component=self.multi))
        self.add_item(self.notes)

    async def on_submit(self,i):
        service.save_squadron(self.designation.value,self.modex_range.value,self.airframe.values[0],int(self.multi.values[0]),self.notes.value)
        view=SquadronView(self.owner)
        await i.response.edit_message(content='Squadron airframe range created.',embed=view.embed(),view=view)


def last_attend_text(value):
    return datetime.fromtimestamp(int(value),timezone.utc).strftime('%Y-%m-%d') if value else 'Never'


class SquadronInspectView(OwnerView):
    def __init__(self,owner,squadron_id,*,index=0,sort='modex',back_index=0,selected_id=None,airframe=None):
        super().__init__(owner,admin=True)
        self.squadron_id=squadron_id;self.sort=sort;self.back_index=back_index
        self.airframe=airframe
        self.rows=service.squadron_slots(squadron_id,sort,airframe=airframe)
        self.index=index%len(self.rows) if self.rows else 0
        if selected_id is not None:
            self.index=next((n for n,r in enumerate(self.rows) if r['id']==selected_id),self.index)
        self.add_item(InspectorSortSelect(sort))
        for button in (self.pg_up,self.up,self.down,self.pg_down):button.disabled=len(self.rows)<2
        selected = self.rows[self.index] if self.rows else None
        occupied = selected and (selected['pilot_discord_id'] or selected['second_crew_discord_id'])
        self.clear.disabled = self.move.disabled = self.edit.disabled = not occupied
        self.assign.disabled = not selected or bool(occupied) or selected['status'] != 'unassigned'

    def embed(self):
        start=(self.index//10)*10
        lines=[]
        for n,r in enumerate(self.rows[start:start+10],start):
            status=str(r['member_status'] or '').casefold()
            color='\x1b[32m' if status=='active' else '\x1b[31m' if status in {'retired','mia'} else ''
            name=r['display_name']
            if not r['pilot_discord_id'] and r['second_crew_discord_id']:name=r['second_name'] or 'WSO/Gunner only'
            lines.append(('> ' if n==self.index else '  ')+color+f"{safe(r['modex'],7):7} {safe(prune_display_name(name, fallback='Unassigned'),32):32} {last_attend_text(r['last_attend'])}"+'\x1b[0m')
        squad=self.rows[0]['designation'] if self.rows else 'Squadron'
        e=discord.Embed(title=f'{safe(squad)} / {safe(self.airframe) or "All Airframes"} — Inspect',description='```ansi\n  Modex   Display name                     Last attend\n'+'\n'.join(lines or ['No slots.'])+'\n```')
        free=sum(not (r['pilot_discord_id'] or r['second_crew_discord_id']) and r['status']=='unassigned' for r in self.rows)
        retired=sum(str(r['member_status'] if r['pilot_discord_id'] else r['second_status'] or '').casefold()=='retired' for r in self.rows)
        active=sum(str(r['member_status'] if r['pilot_discord_id'] else r['second_status'] or '').casefold()=='active' for r in self.rows)
        e.add_field(name='Range Summary',value=f'**Free spots:** {free}\n**Retired Slots:** {retired}\n**Active Slots:** {active}',inline=False)
        if self.rows:
            r=self.rows[self.index]
            e.add_field(name='Selected Slot',value=f"MODEX **{safe(r['modex'])}** / {safe(r['airframe'])}\nPilot: {safe(r['display_name'])} ({r['member_status'] or 'Unassigned'})",inline=False)
            if r['pilot_discord_id'] or r['second_crew_discord_id']:
                add_saved_livery_details(e, r)
        e.set_footer(text=f"Page {self.index//10+1}/{max(1,(len(self.rows)+9)//10)} • Dates in UTC • Last attend: oldest first, unassigned last • Active green / Retired red")
        return e

    async def refresh(self,i,*,selected_id=None):
        view=SquadronInspectView(self.owner,self.squadron_id,index=self.index,sort=self.sort,back_index=self.back_index,selected_id=selected_id,airframe=self.airframe)
        await i.response.edit_message(content=None,embed=view.embed(),view=view)

    @discord.ui.button(label='Pg Up',style=discord.ButtonStyle.primary,row=1)
    async def pg_up(self,i,b):
        page=(self.index//10-1)%((len(self.rows)+9)//10)
        self.index=min(page*10+self.index%10,len(self.rows)-1);await self.refresh(i)

    @discord.ui.button(label='Up',style=discord.ButtonStyle.primary,row=1)
    async def up(self,i,b):self.index=(self.index-1)%len(self.rows);await self.refresh(i)

    @discord.ui.button(label='Back',style=discord.ButtonStyle.secondary,row=1)
    async def back(self,i,b):
        view=SquadronView(self.owner,self.back_index)
        await i.response.edit_message(content=None,embed=view.embed(),view=view)

    @discord.ui.button(label='Down',style=discord.ButtonStyle.primary,row=1)
    async def down(self,i,b):self.index=(self.index+1)%len(self.rows);await self.refresh(i)

    @discord.ui.button(label='Pg Down',style=discord.ButtonStyle.primary,row=1)
    async def pg_down(self,i,b):
        page=(self.index//10+1)%((len(self.rows)+9)//10)
        self.index=min(page*10+self.index%10,len(self.rows)-1);await self.refresh(i)

    @discord.ui.button(label='Clear',style=discord.ButtonStyle.danger,row=2)
    async def clear(self,i,b):
        view=ConfirmClearSlotView(self.owner,self.rows[self.index],self.squadron_id,self.index,self.sort,self.back_index,airframe=self.airframe)
        await i.response.edit_message(embed=view.embed(),view=view)

    @discord.ui.button(label='Assign Pilot', style=discord.ButtonStyle.success, row=2)
    async def assign(self, i, b):
        await i.response.send_modal(AssignSlotModal(self))

    @discord.ui.button(label='Move / Swap', style=discord.ButtonStyle.primary, row=2)
    async def move(self, i, b):
        await i.response.send_modal(MoveSlotModal(self))

    @discord.ui.button(label='Edit Entry', style=discord.ButtonStyle.primary, row=2)
    async def edit(self, i, b):
        await i.response.send_modal(EditLiverySlotModal(self))


class InspectorSortSelect(discord.ui.Select):
    def __init__(self,selected):
        super().__init__(placeholder='Sort',row=0,options=[
            discord.SelectOption(label='Modex',value='modex',default=selected=='modex'),
            discord.SelectOption(label='Last attend',value='last_attend',default=selected=='last_attend')])

    async def callback(self,i):
        view=self.view
        view.sort=self.values[0]
        view.index=0
        await view.refresh(i)


class EditLiverySlotModal(OwnerModal):
    def __init__(self, inspector):
        self.inspector = inspector
        self.slot = inspector.rows[inspector.index]
        super().__init__(inspector.owner, f"Edit MODEX {self.slot['modex']}", admin=True)
        self.second = None
        if self.slot['multi_crew']:
            member_id = self.slot['second_crew_discord_id']
            defaults = [discord.Object(id=int(member_id))] if member_id else []
            self.second = discord.ui.UserSelect(required=False, min_values=0, max_values=1, default_values=defaults)
            self.add_item(discord.ui.Label(text='EWO/WSO/Gunner',
                                           description='Clear the selection to remove the second crew member.',
                                           component=self.second))
        self.chief = discord.ui.TextInput(label='Crew Chief', default=self.slot['crew_chief'] or '',
                                          required=False, max_length=150)
        self.origin = discord.ui.TextInput(label='City / State', default=self.slot['origin'] or '',
                                           required=False, max_length=150)
        self.notes = discord.ui.TextInput(label='Notes visible to assigned crew', default=self.slot['livery_notes'] or '',
                                           style=discord.TextStyle.paragraph, required=False, max_length=1000)
        for item in (self.chief, self.origin, self.notes):
            self.add_item(item)

    async def on_submit(self, i):
        second_crew_id = self.slot['second_crew_discord_id']
        if self.second is not None:
            second_crew_id = str(self.second.values[0].id) if self.second.values else None
        service.edit_livery_slot(self.slot['id'], self.slot['clear_token'], second_crew_id=second_crew_id,
                                 crew_chief=self.chief.value, origin=self.origin.value, notes=self.notes.value)
        view = self.inspector
        refreshed = SquadronInspectView(view.owner, view.squadron_id, index=view.index, sort=view.sort,
                                        back_index=view.back_index, airframe=view.airframe, selected_id=self.slot['id'])
        await i.response.edit_message(content=f"Saved MODEX {self.slot['modex']}.",
                                      embed=refreshed.embed(), view=refreshed)


class AssignSlotModal(OwnerModal):
    def __init__(self, inspector):
        self.inspector = inspector
        self.slot = inspector.rows[inspector.index]
        super().__init__(inspector.owner, f"Assign Pilot to MODEX {self.slot['modex']}", admin=True)
        self.pilot = discord.ui.UserSelect(placeholder='Select a pilot', required=True)
        self.add_item(discord.ui.Label(text='Pilot', component=self.pilot))

    async def on_submit(self, i):
        pilot = self.pilot.values[0]
        if pilot.bot:
            raise ValueError('Choose a member account for the pilot.')
        assigned = service.assign_slot(self.slot['id'], pilot.id, i.user.id)
        view = self.inspector
        refreshed = SquadronInspectView(view.owner, view.squadron_id, index=view.index, sort=view.sort,
                                        back_index=view.back_index, airframe=view.airframe, selected_id=assigned['id'])
        await i.response.edit_message(content=f"Assigned MODEX {assigned['modex']}. Finish the artwork from the Admin Panel.",
                                      embed=refreshed.embed(), view=refreshed)


class MoveSlotModal(OwnerModal):
    def __init__(self, inspector):
        self.inspector = inspector
        self.slot = inspector.rows[inspector.index]
        super().__init__(inspector.owner, f"Move MODEX {self.slot['modex']}", admin=True)
        self.modex = discord.ui.TextInput(label='Destination MODEX', max_length=5, placeholder='Same squadron and airframe')
        self.add_item(self.modex)

    async def on_submit(self, i):
        source, target = service.move_preview(self.slot['id'], self.modex.value)
        if source['move_token'] != self.slot['clear_token']:
            raise ValueError('The source slot changed. Refresh the inspector and review it again.')
        view = ConfirmMoveSlotView(self.inspector, source, target)
        await i.response.edit_message(content=None, embed=view.embed(), view=view)


class ConfirmMoveSlotView(OwnerView):
    def __init__(self, inspector, source, target):
        super().__init__(inspector.owner, admin=True)
        self.inspector = inspector
        self.source = source
        self.target = target
        self.confirm.label = 'Confirm Swap' if target['crew_names'] else 'Confirm Move'

    def embed(self):
        source, target = self.source, self.target
        return discord.Embed(title=self.confirm.label, description=(
            f"**MODEX {safe(source['modex'])} → {safe(target['modex'])}** · {safe(source['crew_names'])}\n"
            + (f"**MODEX {safe(target['modex'])} → {safe(source['modex'])}** · {safe(target['crew_names'])}\n"
               if target['crew_names'] else '')
            + '\nCrew and open requests move together. Run Scan for Updates to flag artwork with the old MODEX.'
        ))

    @discord.ui.button(label='Confirm Move', style=discord.ButtonStyle.danger)
    async def confirm(self, i, b):
        source, target = self.source, self.target
        swapped = service.move_slot(source['id'], target['id'], i.user.id, source['move_token'], target['move_token'])
        view = self.inspector
        refreshed = SquadronInspectView(view.owner, view.squadron_id, index=view.index, sort=view.sort,
                                        back_index=view.back_index, airframe=view.airframe, selected_id=target['id'])
        action = 'Crew assignments swapped.' if swapped else 'Crew assignment moved.'
        await i.response.edit_message(content=f'{action} Run Scan for Updates to check the artwork.',
                                      embed=refreshed.embed(), view=refreshed)

    @discord.ui.button(label='Cancel', style=discord.ButtonStyle.secondary)
    async def cancel(self, i, b):
        await self.inspector.refresh(i, selected_id=self.source['id'])


class ConfirmClearSlotView(OwnerView):
    def __init__(self,owner,record,squadron_id,index,sort,back_index,*,airframe=None):
        super().__init__(owner,admin=True)
        self.airframe=airframe
        self.record=record;self.squadron_id=squadron_id;self.index=index;self.sort=sort;self.back_index=back_index

    def embed(self):
        r=self.record
        e=discord.Embed(title='Confirm Clear Livery Slot',color=discord.Color.red(),description=(
            f"Clear **{safe(r['designation'])} / {safe(r['airframe'])} / MODEX {safe(r['modex'])}**?\n\n"
            f"Pilot: **{safe(r['display_name'])}** ({r['member_status'] or 'Unassigned'})\n"
            f"Last attend: {last_attend_text(r['last_attend'])}\n"
            f"WSO/Gunner: **{safe(r['second_name']) or 'None'}** ({r['second_status'] or 'N/A'})\n\n"
            'This removes both crew assignments, clears their chief, origin, saved notes, and artwork snapshot, and cancels open requests for this slot. '
            'The MODEX, airframe, and bureau number remain available for reassignment.'))
        return e

    @discord.ui.button(label='Confirm Clear',style=discord.ButtonStyle.danger)
    async def confirm(self,i,b):
        service.clear_slot(self.record['id'],i.user.id,self.record['clear_token'])
        view=SquadronInspectView(self.owner,self.squadron_id,index=self.index,sort=self.sort,back_index=self.back_index,selected_id=self.record['id'],airframe=self.airframe)
        await i.response.edit_message(content='Slot cleared and available for reassignment.',embed=view.embed(),view=view)

    @discord.ui.button(label='Cancel',style=discord.ButtonStyle.secondary)
    async def cancel(self,i,b):
        view=SquadronInspectView(self.owner,self.squadron_id,index=self.index,sort=self.sort,back_index=self.back_index,selected_id=self.record['id'],airframe=self.airframe)
        await i.response.edit_message(content=None,embed=view.embed(),view=view)


class LiveryCog(commands.Cog):
    def __init__(self,bot):self.bot=bot

    async def cog_load(self):
        await asyncio.to_thread(service.initialize)

    @app_commands.command(name='livery',description='View your liveries and request new artwork or updates.')
    @app_commands.guild_only()
    async def livery(self,i:discord.Interaction):
        error = livery_access_error(i.user)
        if error:
            await i.response.send_message(error, ephemeral=True)
            return
        await i.response.defer(ephemeral=True,thinking=True)
        view=LiveryView(i.user.id,admin=has_livery_staff_access(i.user))
        await i.followup.send(embed=view.embed(),view=view,ephemeral=True)


async def setup(bot):await bot.add_cog(LiveryCog(bot))
