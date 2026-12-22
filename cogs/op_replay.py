from __future__ import annotations

import discord
import io
import logging

from services.permission_service import member_is_admin, member_is_mission_qualified
from services.op_replay_service import (
    ReplayExistsError,
    save_replay,
    validate_replay_attachments,
    zip_replay,
    existing_replay,
)

log = logging.getLogger(__name__)


def queue_replay_situation_refresh(interaction, event_id):
    try:
        from services.situation_room_service import queue_situation_room_refresh
        queue_situation_room_refresh(interaction.client, reason=f'replay uploaded for OP {event_id}')
    except Exception:
        log.exception('Could not queue Situation Room replay refresh for OP %s', event_id)


def replay_upload_style(event_id):
    try:
        exists = existing_replay(event_id) is not None
    except ValueError:
        exists = True
    return discord.ButtonStyle.secondary if exists else discord.ButtonStyle.primary


def replay_upload_label(event_id):
    return 'Replace Replay' if replay_upload_style(event_id) == discord.ButtonStyle.secondary else 'Upload Replay'


async def refresh_upload_button(view, message, event_id, source_interaction=None):
    if view is None:
        return
    try:
        if source_interaction is not None and hasattr(view, 'refresh_replay_report'):
            await view.refresh_replay_report(source_interaction)
            return
        for item in view.children:
            if isinstance(item, discord.ui.Button) and item.label in {'Upload Replay', 'Replace Replay'}:
                item.style = replay_upload_style(event_id)
                item.label = replay_upload_label(event_id)
        if source_interaction is not None:
            await source_interaction.edit_original_response(view=view)
        elif message is not None:
            await message.edit(view=view)
    except Exception:
        log.exception('Could not refresh replay upload button for OP %s', event_id)


async def open_replay_modal(interaction, owner_id, event_id, op_name, view):
    if not await check_replay_admin(interaction, owner_id):
        return
    try:
        if not hasattr(discord.ui, 'FileUpload') or not hasattr(discord.ui, 'Label'):
            await interaction.response.send_message(
                'Replay upload popups require discord.py 2.7 or newer. Update discord.py and restart Airboss.',
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(ReplayUploadModal(
            owner_id, event_id, op_name, source_view=view, source_message=interaction.message,
            source_interaction=interaction,
        ))
    except Exception as error:
        log.exception('Could not open replay upload popup for OP %s', event_id)
        message = f'Could not open replay upload: {type(error).__name__}: {error}'
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


async def check_replay_admin(interaction: discord.Interaction, owner_id: int, *, fresh=False) -> bool:
    member = interaction.user
    if fresh and member.id == owner_id and isinstance(member, discord.Member):
        try:
            # Fetch current membership so a role removed during the upload cannot authorize a save.
            member = await interaction.guild.fetch_member(member.id)
        except Exception:
            log.exception('Could not verify current replay upload Admin role for user %s', member.id)
            await interaction.followup.send('Could not verify your current Admin role. Replay not saved; try again.', ephemeral=True)
            return False
    if member.id == owner_id and isinstance(member, discord.Member) and member_is_admin(member):
        return True
    message = 'Only the Admin who opened these replay controls can use them.'
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)
    return False


def completion_replay_view(interaction: discord.Interaction, event_id: int, op_name: str):
    if isinstance(interaction.user, discord.Member) and member_is_admin(interaction.user):
        return ReplayUploadView(interaction.user.id, event_id, op_name)
    return None


def add_report_replay_buttons(view, member, event_id: int, op_name: str):
    if not isinstance(member, discord.Member):
        return
    if member_is_admin(member):
        view.add_item(ReportReplayUploadButton(view.owner_id, event_id, op_name))
    if member_is_mission_qualified(member):
        view.add_item(ReportReplayDownloadButton(view.owner_id, event_id))


class ReportReplayUploadButton(discord.ui.Button):
    def __init__(self, owner_id, event_id, op_name):
        super().__init__(label=replay_upload_label(event_id), style=replay_upload_style(event_id), row=1)
        self.owner_id, self.event_id, self.op_name = owner_id, event_id, op_name

    async def callback(self, interaction):
        await open_replay_modal(interaction, self.owner_id, self.event_id, self.op_name, self.view)


class ReportReplayDownloadButton(discord.ui.Button):
    def __init__(self, owner_id, event_id):
        super().__init__(label='Download Replay', style=discord.ButtonStyle.success, row=1,
                         disabled=replay_upload_style(event_id) == discord.ButtonStyle.primary)
        self.owner_id, self.event_id = owner_id, event_id

    async def allowed(self, interaction):
        if (interaction.user.id == self.owner_id and isinstance(interaction.user, discord.Member)
                and member_is_mission_qualified(interaction.user)):
            return True
        message = 'Only the Mission Qualified user who opened this report can download its replay.'
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
        return False

    async def callback(self, interaction):
        if not await self.allowed(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            filename, data = await zip_replay(self.event_id, interaction.filesize_limit)
            if not await self.allowed(interaction):
                return
            file = discord.File(io.BytesIO(data), filename=filename)
            try:
                await interaction.followup.send(file=file, ephemeral=True)
            finally:
                file.close()
        except Exception as error:
            await interaction.followup.send(f'Replay not downloaded: {error}', ephemeral=True)


class ReplayUploadView(discord.ui.View):
    def __init__(self, owner_id: int, event_id: int, op_name: str):
        super().__init__(timeout=900)
        self.owner_id, self.event_id, self.op_name = owner_id, event_id, op_name
        self.upload.style = replay_upload_style(event_id)
        self.upload.label = replay_upload_label(event_id)

    async def interaction_check(self, interaction):
        return await check_replay_admin(interaction, self.owner_id)

    @discord.ui.button(label='Upload Replay', style=discord.ButtonStyle.primary)
    async def upload(self, interaction, button):
        await open_replay_modal(interaction, self.owner_id, self.event_id, self.op_name, self)

    @discord.ui.button(label='Skip Replay', style=discord.ButtonStyle.secondary)
    async def skip(self, interaction, button):
        if not await check_replay_admin(interaction, self.owner_id):
            return
        await interaction.response.edit_message(view=None)
        self.stop()


class ReplayUploadModal(discord.ui.Modal):
    def __init__(self, owner_id: int, event_id: int, op_name: str, *, source_view=None, source_message=None, source_interaction=None):
        super().__init__(title=f'{replay_upload_label(event_id)} - OP #{event_id}'[:45], timeout=600)
        self.owner_id, self.event_id, self.op_name = owner_id, event_id, op_name
        self.source_view, self.source_message = source_view, source_message
        self.source_interaction = source_interaction
        self.file_upload = discord.ui.FileUpload(required=True, min_values=3, max_values=3)
        self.add_item(discord.ui.Label(
            text='Replay files (.pngb, .cfg, .vtr)',
            description='Upload all three files; combined size must be under 20 MB.',
            component=self.file_upload,
        ))

    async def interaction_check(self, interaction):
        return await check_replay_admin(interaction, self.owner_id)

    async def on_submit(self, interaction):
        if not await check_replay_admin(interaction, self.owner_id):
            return
        attachments = self.file_upload.values
        try:
            validate_replay_attachments([(a.filename, a.size) for a in attachments])
        except ValueError as error:
            await interaction.response.send_message(str(error), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            files = []
            for attachment in attachments:
                files.append((attachment.filename, await attachment.read()))
                if sum(len(data) for _, data in files) >= 20_000_000:
                    raise ValueError("The combined replay upload must be smaller than 20 MB.")
            # Recheck permission after downloading, before writing or offering replacement.
            if not await check_replay_admin(interaction, self.owner_id, fresh=True):
                return
            destination = await save_replay(self.event_id, self.op_name, files,
                                            uploader_username=interaction.user.name, uploader_id=interaction.user.id)
        except ReplayExistsError as error:
            await interaction.followup.send(
                f'A replay already exists for OP #{self.event_id}. Replace `{error.path.name}`?',
                view=ReplaceReplayView(self.owner_id, self.event_id, self.op_name,
                                       files, interaction.user.name, error.revision,
                                       source_view=self.source_view, source_message=self.source_message,
                                       source_interaction=self.source_interaction),
                ephemeral=True,
            )
            return
        except Exception as error:
            await interaction.followup.send(f'Replay not saved: {error}', ephemeral=True)
            return
        queue_replay_situation_refresh(interaction, self.event_id)
        await interaction.followup.send(f'Replay saved: `{destination.name}`', ephemeral=True)
        await refresh_upload_button(self.source_view, self.source_message, self.event_id, self.source_interaction)


class ReplaceReplayView(discord.ui.View):
    def __init__(self, owner_id, event_id, op_name, files, uploader_username, revision, *, source_view=None, source_message=None, source_interaction=None):
        super().__init__(timeout=600)
        self.owner_id, self.event_id, self.op_name = owner_id, event_id, op_name
        self.files, self.uploader_username, self.revision = files, uploader_username, revision
        self.finished = False
        self.source_view, self.source_message = source_view, source_message
        self.source_interaction = source_interaction

    async def interaction_check(self, interaction):
        return await check_replay_admin(interaction, self.owner_id)

    async def on_timeout(self):
        self.files = []
        self.finished = True

    @discord.ui.button(label='Replace', style=discord.ButtonStyle.danger)
    async def replace(self, interaction, button):
        if not await check_replay_admin(interaction, self.owner_id):
            return
        if self.finished:
            await interaction.response.send_message('This replacement prompt is no longer active.', ephemeral=True)
            return
        self.finished = True
        await interaction.response.defer()
        try:
            if not await check_replay_admin(interaction, self.owner_id, fresh=True):
                await interaction.edit_original_response(content='Replay not replaced: Admin authorization could not be confirmed.', view=None)
                return
            destination = await save_replay(self.event_id, self.op_name, self.files,
                                            uploader_username=self.uploader_username, uploader_id=self.owner_id,
                                            replace_revision=self.revision)
        except Exception as error:
            await interaction.edit_original_response(content=f'Replay not replaced: {error}. Upload again to retry.', view=None)
        else:
            queue_replay_situation_refresh(interaction, self.event_id)
            await interaction.edit_original_response(content=f'Replay replaced: `{destination.name}`', view=None)
            await refresh_upload_button(self.source_view, self.source_message, self.event_id, self.source_interaction)
        finally:
            self.files = []
            self.stop()

    @discord.ui.button(label='Keep Existing', style=discord.ButtonStyle.secondary)
    async def keep(self, interaction, button):
        if not await check_replay_admin(interaction, self.owner_id):
            return
        if self.finished:
            await interaction.response.send_message('This replacement prompt is no longer active.', ephemeral=True)
            return
        self.finished = True
        self.files = []
        await interaction.response.edit_message(content='Existing replay kept.', view=None)
        self.stop()
