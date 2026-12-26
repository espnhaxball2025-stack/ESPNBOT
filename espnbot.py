"""
⚽ ESPNBOT - Bot de Discord para ESPN Haxball

Instalación:   pip install -U "discord.py>=2.4"
Token:         variable de entorno DISCORD_TOKEN (en Render: pestaña Environment)
Arrancar:      python espnbot.py
"""
import json
import os
import re
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import discord
from discord import app_commands
from discord.ext import commands

# ───────────── CONFIGURACIÓN ─────────────
OWNER_USERNAME = "nnahh_arg"   # quien acepta o rechaza los fichajes
OWNER_ID = 1209306943676743740                   # opcional: tu ID de Discord (más seguro que el nombre)
CANAL_MERCADO_ID = 1452673332724891823           # 0 = busca un canal con "mercado" en el nombre
CANAL_ANUNCIOS_ID = 1448813375579623514          # 0 = publica donde uses /anuncios
EMOJI_SIRENA = "sirena"        # nombre del emoji del servidor (si no existe usa 🚨)

CARPETA = Path(__file__).parent
DATOS = CARPETA / "fichajes.json"
EQUIPOS = CARPETA / "equipos.json"
MERCADO = CARPETA / "mercado.json"
ESCUDOS = CARPETA / "escudos"


def cargar(archivo: Path) -> dict:
    if archivo.exists():
        return json.loads(archivo.read_text(encoding="utf-8"))
    return {}


def guardar(archivo: Path = DATOS, datos: dict | None = None) -> None:
    datos = pendientes if datos is None else datos
    archivo.write_text(json.dumps(datos, ensure_ascii=False, indent=2), encoding="utf-8")


pendientes: dict = cargar(DATOS)
equipos: dict = cargar(EQUIPOS)    # {server: {nombre en minúscula: {nombre, rol, escudo}}}
mercado: dict = cargar(MERCADO)    # {server: abierto}


def equipos_de(guild_id: int) -> dict:
    return equipos.get(str(guild_id), {})


def buscar_equipo(guild_id: int, nombre: str):
    return equipos_de(guild_id).get(nombre.strip().casefold())


def mercado_abierto(guild_id: int) -> bool:
    return mercado.get(str(guild_id), True)


def lista_equipos(guild_id: int) -> str:
    return ", ".join(e["nombre"] for e in equipos_de(guild_id).values())[:1500] or "todavía no hay equipos"


def poner_escudo(embed: discord.Embed, equipo: dict) -> dict:
    """Agrega el escudo al embed y devuelve los argumentos extra para send()."""
    if equipo.get("escudo"):
        ruta = ESCUDOS / equipo["escudo"]
        if ruta.exists():
            embed.set_thumbnail(url=f"attachment://{ruta.name}")
            return {"file": discord.File(ruta, filename=ruta.name)}
    return {}


def limpio(texto: str) -> str:
    """Evita que un jugador meta @everyone o menciones en sus formularios."""
    return discord.utils.escape_mentions(texto.strip())


def canal_mercado(guild: discord.Guild):
    if CANAL_MERCADO_ID:
        return guild.get_channel(CANAL_MERCADO_ID)
    return discord.utils.find(lambda c: "mercado" in c.name.lower(), guild.text_channels)


async def buscar_owner(guild: discord.Guild):
    if OWNER_ID:
        return await bot.fetch_user(OWNER_ID)
    miembros = await guild.query_members(query=OWNER_USERNAME, limit=10)
    return discord.utils.get(miembros, name=OWNER_USERNAME)


def emojis_del_server(texto: str, guild: discord.Guild) -> str:
    """Convierte :nombre: en el emoji del servidor (dentro del formulario no se convierten solos)."""
    def cambiar(m):
        emoji = discord.utils.get(guild.emojis, name=m.group(1))
        return str(emoji) if emoji else m.group(0)
    return re.sub(r"(?<!<)(?<!<a):(\w+):", cambiar, texto)


# ───────────── 📢 ANUNCIOS ─────────────
class AnuncioModal(discord.ui.Modal, title="📢 Nuevo anuncio"):
    titulo = discord.ui.TextInput(label="Título", max_length=100)
    noticia = discord.ui.TextInput(
        label="Noticia (**negrita**, # grande, @everyone)",
        style=discord.TextStyle.paragraph,
        max_length=1700,
    )

    def __init__(self, canal):
        super().__init__()
        self.canal = canal

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        sirena = discord.utils.get(guild.emojis, name=EMOJI_SIRENA) or "🚨"
        mensaje = (f"# {sirena} {self.titulo.value} {sirena}\n\n"
                   f"{emojis_del_server(self.noticia.value, guild)}")
        if len(mensaje) > 2000:
            await interaction.followup.send("❌ El anuncio es muy largo. Acá está tu texto:", ephemeral=True)
            await interaction.followup.send(self.noticia.value, ephemeral=True)
            return
        try:
            await self.canal.send(mensaje, allowed_mentions=discord.AllowedMentions.all())
        except discord.HTTPException:
            await interaction.followup.send("❌ No pude publicar. Revisá mis permisos en ese canal.", ephemeral=True)
            return
        await interaction.followup.send(f"✅ Anuncio publicado en {self.canal.mention}", ephemeral=True)


# ───────────── ✍️ FICHAJES ─────────────
class BotonFichaje(discord.ui.DynamicItem[discord.ui.Button],
                   template=r"fichaje:(?P<accion>si|no):(?P<id>\d+)"):
    """Botones del MD. Siguen funcionando aunque reinicies el bot."""

    def __init__(self, accion: str, pedido_id: str):
        self.accion, self.pedido_id = accion, pedido_id
        super().__init__(discord.ui.Button(
            label="Aceptar" if accion == "si" else "Rechazar",
            emoji="✅" if accion == "si" else "✖️",
            style=discord.ButtonStyle.success if accion == "si" else discord.ButtonStyle.danger,
            custom_id=f"fichaje:{accion}:{pedido_id}",
        ))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["accion"], match["id"])

    async def callback(self, interaction: discord.Interaction):
        # pop antes de cualquier await: un doble clic no publica dos veces
        pedido = pendientes.pop(self.pedido_id, None)
        if not pedido:
            await interaction.response.send_message("⚠️ Este pedido ya fue resuelto.", ephemeral=True)
            return
        await interaction.response.defer()
        aceptado = self.accion == "si"

        if aceptado:
            try:
                guild = bot.get_guild(pedido["guild"])
                canal = canal_mercado(guild) if guild else None
                equipo = equipos_de(pedido["guild"]).get(pedido["equipo"].casefold())
                rol = guild.get_role(equipo["rol"]) if guild and equipo else None
                if canal is None or rol is None:
                    raise ValueError("falta el canal o el equipo")
                miembro = await guild.fetch_member(pedido["jugador"])
                ids = {e["rol"] for e in equipos_de(guild.id).values()}
                viejos = [r for r in miembro.roles if r.id in ids and r != rol]
                ya_lo_tenia = rol in miembro.roles
                await miembro.add_roles(rol, reason="Fichaje aceptado")
                if viejos:  # un jugador, un solo equipo
                    await miembro.remove_roles(*viejos, reason="Cambió de equipo")

                embed = discord.Embed(title="✍️ ¡FICHAJE CONFIRMADO! ⚽", color=0x2ECC71,
                                      timestamp=discord.utils.utcnow())
                embed.description = f"{miembro.mention} es nuevo jugador de **{equipo['nombre']}** 🔥"
                embed.add_field(name="🛡️ Equipo", value=equipo["nombre"])
                embed.add_field(name="📝 Contrato", value=pedido["contrato"])
                embed.set_footer(text="ESPN Haxball • Mercado de pases")
                try:
                    await canal.send(miembro.mention, embed=embed, **poner_escudo(embed, equipo),
                                     allowed_mentions=discord.AllowedMentions(users=True))
                except discord.HTTPException:
                    if not ya_lo_tenia:
                        await miembro.remove_roles(rol)
                    if viejos:
                        await miembro.add_roles(*viejos)
                    raise
            except (discord.HTTPException, ValueError):
                pendientes[self.pedido_id] = pedido
                await interaction.followup.send("❌ No pude completar el fichaje. Revisá que el jugador siga en el server, que el equipo exista, el canal de mercado y que mi rol esté arriba de los de equipos.")
                return

        guardar()
        estado = "✅ ACEPTADO" if aceptado else "❌ RECHAZADO"
        await interaction.edit_original_response(
            content=f"{interaction.message.content}\n\n**{estado}**", view=None)
        try:
            jugador = await bot.fetch_user(pedido["jugador"])
            await jugador.send(f"{estado}: tu fichaje por **{pedido['equipo']}** ({pedido['contrato']}).")
        except discord.HTTPException:
            pass  # tiene los MD cerrados


class FicharModal(discord.ui.Modal, title="✍️ Pedido de fichaje"):
    equipo = discord.ui.TextInput(label="Nombre del equipo", max_length=60)
    contrato = discord.ui.TextInput(label="Contrato (tiempo en el club)",
                                    placeholder="Ej: 2 temporadas / 3 meses", max_length=60)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        jugador = interaction.user
        if not mercado_abierto(interaction.guild_id):
            await interaction.followup.send("🔒 El mercado de pases está cerrado.", ephemeral=True)
            return
        equipo = buscar_equipo(interaction.guild_id, self.equipo.value)
        if equipo is None:
            await interaction.followup.send(f"❌ Ese equipo no existe. Equipos: {lista_equipos(interaction.guild_id)}",
                                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            return
        if jugador.get_role(equipo["rol"]):
            await interaction.followup.send("⚠️ Ya estás en ese equipo.", ephemeral=True)
            return
        if any(p["jugador"] == jugador.id and p["guild"] == interaction.guild_id
               for p in pendientes.values()):
            await interaction.followup.send("⏳ Ya tenés un fichaje pendiente.", ephemeral=True)
            return
        pedido_id = str(interaction.id)
        pedido = {"guild": interaction.guild_id, "jugador": jugador.id,
                  "equipo": equipo["nombre"], "contrato": limpio(self.contrato.value)}
        pendientes[pedido_id] = pedido
        try:
            owner = await buscar_owner(interaction.guild)
            if owner is None:
                raise ValueError("owner no encontrado")
            vista = discord.ui.View(timeout=None)
            vista.add_item(BotonFichaje("si", pedido_id))
            vista.add_item(BotonFichaje("no", pedido_id))
            await owner.send(
                f"📩 **Nuevo pedido de fichaje**\n👤 Jugador: {jugador.mention} (`{jugador.name}`)\n"
                f"🛡️ Equipo: {pedido['equipo']}\n📝 Contrato: {pedido['contrato']}",
                view=vista)
        except (discord.HTTPException, ValueError, TimeoutError):
            pendientes.pop(pedido_id, None)
            await interaction.followup.send("❌ No pude mandar el pedido. El encargado tiene que estar en el server y con los MD abiertos.", ephemeral=True)
            return
        guardar()
        await interaction.followup.send("📨 Pedido enviado. Te aviso por MD cuando se resuelva.", ephemeral=True)


# ───────────── 👋 RENUNCIAS ─────────────
class ConfirmarRenuncia(discord.ui.View):
    def __init__(self, equipo: str, motivo: str):
        super().__init__(timeout=180)
        self.equipo, self.motivo = equipo, motivo

    @discord.ui.button(label="Confirmar", emoji="✅", style=discord.ButtonStyle.success)
    async def confirmar(self, interaction: discord.Interaction, _):
        if self.is_finished():
            return
        self.stop()
        canal = canal_mercado(interaction.guild)
        equipo = buscar_equipo(interaction.guild_id, self.equipo)
        rol = interaction.guild.get_role(equipo["rol"]) if equipo else None
        embed = discord.Embed(title="👋 RENUNCIA OFICIAL", color=0xE74C3C,
                              timestamp=discord.utils.utcnow())
        embed.description = f"{interaction.user.mention} deja **{self.equipo}**"
        embed.add_field(name="💬 Motivo", value=self.motivo, inline=False)
        embed.set_thumbnail(url=interaction.user.display_avatar.url)
        embed.set_footer(text="ESPN Haxball • Mercado de pases")
        await interaction.response.defer()
        try:
            if canal is None:
                raise ValueError("sin canal")
            if rol is None or not interaction.user.get_role(rol.id):
                raise ValueError("no está en el equipo")
            await interaction.user.remove_roles(rol, reason="Renuncia")
            try:
                await canal.send(embed=embed)
            except discord.HTTPException:
                await interaction.user.add_roles(rol)
                raise
        except (discord.HTTPException, ValueError):
            await interaction.edit_original_response(content="❌ No pude procesar la renuncia. Revisá el canal de mercado y los permisos del bot.", view=None)
            return
        await interaction.edit_original_response(content=f"✅ Renuncia publicada en {canal.mention}", view=None)

    @discord.ui.button(label="Cancelar", emoji="✖️", style=discord.ButtonStyle.danger)
    async def cancelar(self, interaction: discord.Interaction, _):
        self.stop()
        await interaction.response.edit_message(content="🚫 Renuncia cancelada.", view=None)


class RenunciarModal(discord.ui.Modal, title="👋 Renunciar a un equipo"):
    equipo = discord.ui.TextInput(label="¿De qué equipo te vas?", max_length=60)
    motivo = discord.ui.TextInput(label="Motivo", style=discord.TextStyle.paragraph, max_length=500)

    async def on_submit(self, interaction: discord.Interaction):
        datos = buscar_equipo(interaction.guild_id, self.equipo.value)
        if datos is None or not interaction.user.get_role(datos["rol"]):
            await interaction.response.send_message("❌ No estás en ese equipo.", ephemeral=True)
            return
        equipo, motivo = datos["nombre"], limpio(self.motivo.value)
        await interaction.response.send_message(
            f"⚠️ ¿Confirmás que te vas de **{equipo}**?\n💬 {motivo}",
            view=ConfirmarRenuncia(equipo, motivo), ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())


# ───────────── 🤖 BOT ─────────────
class EspnBot(commands.Bot):
    sincronizado = False

    async def setup_hook(self):
        self.add_dynamic_items(BotonFichaje)

    async def on_ready(self):
        if not self.sincronizado:
            for guild in self.guilds:  # por servidor: los comandos aparecen al toque
                self.tree.copy_global_to(guild=guild)
                await self.tree.sync(guild=guild)
            # borra los comandos globales que haya dejado un bot anterior
            self.tree.clear_commands(guild=None)
            await self.tree.sync()
            self.sincronizado = True
        await self.change_presence(activity=discord.Activity(
            type=discord.ActivityType.watching, name="ESPN Haxball ⚽"))
        print(f"✅ {self.user} conectado")


intents = discord.Intents.default()
intents.members = True  # necesario para /plantilla (activalo en el Developer Portal)
bot = EspnBot(command_prefix="!", intents=intents)


@bot.tree.command(name="anuncios", description="📢 Publicar una noticia")
@app_commands.describe(canal="Dónde publicarla (opcional)")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def anuncios(interaction: discord.Interaction, canal: discord.TextChannel | None = None):
    destino = canal or interaction.guild.get_channel(CANAL_ANUNCIOS_ID) or interaction.channel
    await interaction.response.send_modal(AnuncioModal(destino))


@bot.tree.command(name="fichar", description="✍️ Pedir fichaje por un equipo")
@app_commands.guild_only()
async def fichar(interaction: discord.Interaction):
    await interaction.response.send_modal(FicharModal())


@bot.tree.command(name="renunciar", description="👋 Irte de tu equipo")
@app_commands.guild_only()
async def renunciar(interaction: discord.Interaction):
    await interaction.response.send_modal(RenunciarModal())


async def autocompletar_equipo(interaction: discord.Interaction, actual: str):
    return [app_commands.Choice(name=e["nombre"], value=e["nombre"])
            for e in equipos_de(interaction.guild_id).values()
            if actual.casefold() in e["nombre"].casefold()][:25]


@bot.tree.command(name="crearequipo", description="🛡️ Crear un equipo")
@app_commands.describe(nombre="Nombre del equipo", escudo="Imagen del escudo (opcional)",
                       rol="Usar un rol que ya existe (opcional)")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def crearequipo(interaction: discord.Interaction,
                      nombre: app_commands.Range[str, 1, 60],
                      escudo: discord.Attachment | None = None,
                      rol: discord.Role | None = None):
    es_owner = (interaction.user.id == OWNER_ID if OWNER_ID
                else interaction.user.name == OWNER_USERNAME)
    if not es_owner:
        await interaction.response.send_message("❌ Solo el dueño puede crear equipos.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    nombre = limpio(nombre)
    clave = nombre.casefold()
    del_server = equipos.setdefault(str(guild.id), {})

    async def error(texto):
        await interaction.followup.send(f"❌ {texto}", ephemeral=True)

    if not nombre or clave in del_server:
        return await error("Ese equipo ya existe o el nombre está vacío.")
    extension = None
    if escudo:
        extension = Path(escudo.filename).suffix.lower()
        if extension not in (".png", ".jpg", ".jpeg", ".gif", ".webp") or escudo.size > 5_000_000:
            return await error("El escudo tiene que ser una imagen de menos de 5 MB.")
    if rol:
        if not rol.is_assignable() or rol.permissions.administrator or rol.permissions.manage_guild:
            return await error("No puedo usar ese rol (está arriba del mío o tiene permisos de admin).")
        if any(e["rol"] == rol.id for e in del_server.values()):
            return await error("Ese rol ya es de otro equipo.")
    try:
        rol = rol or await guild.create_role(name=nombre, permissions=discord.Permissions.none(), hoist=True)
        archivo = None
        if escudo:
            ESCUDOS.mkdir(exist_ok=True)
            archivo = f"{rol.id}{extension}"
            await escudo.save(ESCUDOS / archivo)
    except discord.HTTPException:
        return await error("No pude crear el equipo. Necesito el permiso Gestionar roles.")
    del_server[clave] = {"nombre": nombre, "rol": rol.id, "escudo": archivo}
    guardar(EQUIPOS, equipos)
    await interaction.followup.send(f"🛡️ Equipo **{nombre}** creado con el rol {rol.mention}", ephemeral=True)


@bot.tree.command(name="plantilla", description="📋 Ver los jugadores de un equipo")
@app_commands.guild_only()
@app_commands.autocomplete(equipo=autocompletar_equipo)
async def plantilla(interaction: discord.Interaction, equipo: str):
    datos = buscar_equipo(interaction.guild_id, equipo)
    rol = interaction.guild.get_role(datos["rol"]) if datos else None
    if rol is None:
        await interaction.response.send_message("❌ No encontré ese equipo.", ephemeral=True)
        return
    jugadores = "\n".join(f"⚽ {m.mention}" for m in sorted(rol.members, key=lambda m: m.display_name.casefold()))
    embed = discord.Embed(title=f"📋 Plantilla de {datos['nombre']}", color=rol.color,
                          description=jugadores[:4000] or "Sin jugadores todavía 🥲")
    embed.set_footer(text=f"👥 {len(rol.members)} jugadores")
    await interaction.response.send_message(embed=embed, **poner_escudo(embed, datos))


@bot.tree.command(name="mercado", description="🔓 Abrir o cerrar el mercado de pases")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.choices(accion=[app_commands.Choice(name="abrir", value="abrir"),
                              app_commands.Choice(name="cerrar", value="cerrar")])
async def mercado_cmd(interaction: discord.Interaction, accion: app_commands.Choice[str]):
    abrir = accion.value == "abrir"
    mercado[str(interaction.guild_id)] = abrir
    guardar(MERCADO, mercado)
    aviso = "🔓 **¡EL MERCADO DE PASES ESTÁ ABIERTO!** ✍️" if abrir else "🔒 **EL MERCADO DE PASES ESTÁ CERRADO** ⛔"
    canal = canal_mercado(interaction.guild)
    try:
        if canal is None:
            raise ValueError
        await canal.send(aviso)
        respuesta = f"✅ Listo, avisé en {canal.mention}"
    except (discord.HTTPException, ValueError):
        respuesta = "✅ Estado guardado, pero no pude avisar en el canal de mercado."
    await interaction.response.send_message(respuesta, ephemeral=True)


def keep_alive():
    """Mini página web para que UptimeRobot tenga a quién visitar."""
    class Ping(BaseHTTPRequestHandler):
        def responder(self):
            self.send_response(200)
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(b"ESPNBOT online")

        do_GET = do_HEAD = responder

    servidor = HTTPServer(("0.0.0.0", int(os.getenv("PORT", 8080))), Ping)
    Thread(target=servidor.serve_forever, daemon=True).start()


if __name__ == "__main__":
    keep_alive()

    TOKEN = os.getenv("DISCORD_TOKEN")
    if not TOKEN:
        print("Error: No se ha configurado la variable de entorno DISCORD_TOKEN.")
    else:
        bot.run(TOKEN)
