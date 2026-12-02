from enum import *
import constid
import bels
import parse_sdf

# Aggregated model-level BEL dedup audit trail, filled during tile type
# construction: {(tile_type, site_type, bel_name): folded_variant_count}
BEL_DEDUP_STATS = {}
# (tile_type, site_type, bel_name) -> dropped non-primary copies with a real
# connectivity conflict (kept primary copy); reasons in BEL_DEDUP_DROP_REASONS.
BEL_DEDUP_DROPPED = {}
BEL_DEDUP_DROP_REASONS = {}
# Aggregated model-level SITE-PIP dedup audit trail: site pips are emitted per
# site variant; identical (site, bel, bel_input) copies across variants are
# folded onto the primary-variant pip record.
# {(tile_type, site_type, bel_name, bel_pin): folded_variant_count}
SITEPIP_DEDUP_STATS = {}
# {(tile_type, site_type, bel_name, bel_pin): (kept_variant, dropped_variant,
#   reason)} for copies whose connectivity genuinely differs across variants.
SITEPIP_DEDUP_DROPPED = {}

class NextpnrPipType(Enum):
	TILE_ROUTING = 0
	SITE_ENTRANCE = 1
	SITE_EXIT = 2
	SITE_INTERNAL = 3
	LUT_PERMUTATION = 4
	LUT_ROUTETHRU = 5
	CONST_DRIVER = 6

class NextpnrBelPin:
	def __init__(self, bel, port):
		self.bel = bel
		self.port = constid.make(port)

class NextpnrWire:
	def __init__(self, name, index, intent, timing_class):
		self.name = constid.make(name)
		self.index = index
		self.is_site = False
		self.site = 0
		self.intent = intent
		self.timing_class = timing_class
		self.pips_uh = []
		self.pips_dh = []
		self.belpins = []

class NextpnrPip:
	def __init__(self, index, from_wire, to_wire, timing_class, pip_type):
		self.index = index
		self.from_wire = from_wire
		self.to_wire = to_wire
		self.timing_class = timing_class
		self.pip_type = pip_type
		self.bel = -1
		self.extra_data = 0
		self.site = -1
		self.site_variant = -1

class NextpnrBelWire:
	def __init__(self, name, port_type, wire):
		self.name = name
		self.port_type = port_type
		self.wire = wire

class NextpnrBel:
	def __init__(self, name, index, bel_type, native_type, site, site_type, site_variant, z, is_routing):
		self.name = constid.make(name)
		self.index = index
		self.bel_type = constid.make(bel_type)
		self.native_type = constid.make(native_type)
		self.site = site
		self.site_type = site_type
		self.site_variant = site_variant
		self.z = z
		self.is_routing = is_routing
		self.belports = []

class NextpnrSiteInst:
	def __init__(self, name, package_pin, site_xy, rel_xy, inter_xy):
		self.name = name
		self.package_pin = package_pin
		self.site_xy = site_xy
		self.rel_xy = rel_xy
		self.inter_xy = inter_xy

class NextpnrTileInst:
	def __init__(self, index, name, tile_type):
		self.index = index
		self.name = name
		self.tile_type = tile_type
		self.tilewire_to_node = []
		self.sites = []

def lookup_port_type(t):
	if t == "INPUT":
		return 0
	elif t == "OUTPUT":
		return 1
	elif t == "BIDIR":
		return 2
	else:
		assert False

# Constant timing scale factors
r_scale = 1000 # mOhm
c_scale = 1000 # fF
del_scale = 1000 # ps

class NextpnrPipTimingClass:
	def __init__(self, is_buffered, min_delay, max_delay, r, c):
		self.is_buffered = 1 if is_buffered else 0
		self.min_delay = int(min_delay * del_scale)
		self.max_delay = int(max_delay * del_scale)
		self.r = int(r * r_scale)
		self.c = int(c * c_scale)
	def __eq__(self, other):
		return self.is_buffered == other.is_buffered and self.min_delay == other.min_delay and \
			self.max_delay == other.max_delay and self.r == other.r and self.c == other.c
	def __ne__(self, other):
		return self.is_buffered != other.is_buffered or self.min_delay != other.min_delay or \
			self.max_delay != other.max_delay or self.r != other.r or self.c != other.c
	def __hash__(self):
		return hash((self.is_buffered, self.min_delay, self.max_delay, self.r, self.c))

class NextpnrWireTimingClass:
	def __init__(self, r, c):
		self.r = int(r * r_scale)
		self.c = int(c * c_scale)
	def __eq__(self, other):
		return self.r == other.r and self.c == other.c
	def __ne__(self, other):
		return self.r != other.r or self.c != other.c
	def __hash__(self):
		return hash((self.r, self.c))

class NextpnrPropDelay:
	def __init__(self, from_port, to_port, min_delay, max_delay):
		self.from_port = constid.make(from_port)
		self.to_port = constid.make(to_port)
		self.min_delay = int(min_delay * del_scale)
		self.max_delay = int(max_delay * del_scale)
	@staticmethod
	def from_sdf_iopath(iopath):
		return NextpnrPropDelay(iopath.from_pin, iopath.to_pin,
			min(iopath.rising.minv, iopath.falling.minv),
			max(iopath.rising.maxv, iopath.falling.maxv)
		)
	@staticmethod
	def from_sdf_interconn(ic):
		return NextpnrPropDelay(ic.from_net, ic.to_net,
			min(ic.rising.minv, ic.falling.minv),
			max(ic.rising.maxv, ic.falling.maxv)
		)

class NextpnrTmgChkType(Enum):
	TIMING_CHECK_SETUP = 0
	TIMING_CHECK_HOLD  = 1
	TIMING_CHECK_WIDTH = 2

class NextpnrTimingCheck:
	def __init__(self, chktype, sig_port, clock_port, min_value, max_value):
		self.chktype = chktype
		self.sig_port = constid.make(sig_port)
		self.clock_port = constid.make(clock_port)
		self.min_value = int(min_value * del_scale)
		self.max_value = int(max_value * del_scale)
	@staticmethod
	def from_sdf_setuphold(sh):
		return [
			NextpnrTimingCheck(NextpnrTmgChkType.TIMING_CHECK_SETUP, sh.pin, sh.clock,
				sh.setup.minv, sh.setup.maxv),
			NextpnrTimingCheck(NextpnrTmgChkType.TIMING_CHECK_HOLD, sh.pin, sh.clock,
				sh.hold.minv, sh.hold.maxv),
		]
	@staticmethod
	def from_sdf_width(w):
		NextpnrTimingCheck(NextpnrTmgChkType.TIMING_CHECK_WIDTH, sh.clock, sh.clock,
				w.width.minv, w.width.maxv)

class NextpnrCellTiming:
	def __init__(self, variant_name):
		self.variant_name = constid.make(variant_name)
		self.delays = []
		self.checks = []
	def sort(self):
		# Sort delays and checks by pin constid; so we can do a binary search in nextpnr
		# to save time
		self.delays.sort(key=lambda d: (d.to_port, d.from_port))
		self.checks.sort(key=lambda c: (c.sig_port, c.clock_port))
	@staticmethod
	def from_sdf_cell(sdfc):
		cell = NextpnrCellTiming(sdfc.type)
		for entry in sdfc.entries:
			if isinstance(entry, parse_sdf.IOPath):
				cell.delays.append(NextpnrPropDelay.from_sdf_iopath(entry))
			elif isinstance(entry, parse_sdf.SetupHoldCheck):
				cell.checks.append(NextpnrTimingCheck.from_sdf_setuphold(entry))
			elif isinstance(entry, parse_sdf.WidthCheck):
				cell.checks.append(NextpnrTimingCheck.from_sdf_width(entry))
			else:
				assert False, "unknown SDF entry type"
		for interconn in sorted(sdfc.interconnect.values(), key=lambda ic: (ic.to_net, ic.from_net)):
			cell.delays.append(NextpnrPropDelay.from_sdf_interconn(interconn))
		cell.sort()
		return cell

class NextpnrInstanceTiming:
	def __init__(self, inst_name):
		self.inst_name = constid.make(inst_name)
		self.variants = []
	def sort(self):
		# Sort variants by name constid; so we can do a binary search
		self.variants.sort(key=lambda v: v.variant_name)
		for variant in self.variants:
			variant.sort()

class NextpnrTileCellTiming:
	def __init__(self, tile_type):
		self.tile_type = constid.make(tile_type)
		self.instances = []
		self.instance_name_to_index = {}
	def sort(self):
		# Sort variants by name constid; so we can do a binary search
		self.instances.sort(key=lambda i: i.inst_name)
		self.instance_name_to_index = {}
		for idx, instance in enumerate(self.instances):
			self.instance_name_to_index[instance.inst_name] = idx
			instance.sort()

	@staticmethod
	def from_sdf(tile_type, sdf):
		tmg = NextpnrTileCellTiming(tile_type)
		instances = {}
		for cell in sorted(sdf.cells.values(), key=lambda c: (c.inst, c.type)):
			if cell.inst not in instances:
				instances[cell.inst] = NextpnrInstanceTiming(cell.inst)
			instances[cell.inst].variants.append(NextpnrCellTiming.from_sdf_cell(cell))
		tmg.instances = list(instances.values())
		tmg.sort()
		return tmg

class NextpnrTimingData:
	def __init__(self):
		self.pip_classes = {}
		self.wire_classes = {}
		self.tiles = []
		self.tile_type_to_tile_index = {}
	def get_pip_class(self, is_buffered, min_delay, max_delay, r, c):
		tc = NextpnrPipTimingClass(is_buffered, min_delay, max_delay, r, c)
		if tc not in self.pip_classes:
			idx = len(self.pip_classes)
			self.pip_classes[tc] = idx
			return idx
		else:
			return self.pip_classes[tc]
	def get_wire_class(self, r, c):
		tc = NextpnrWireTimingClass(r, c)
		if tc not in self.wire_classes:
			idx = len(self.wire_classes)
			self.wire_classes[tc] = idx
			return idx
		else:
			return self.wire_classes[tc]
	def add_tile(self, tile_data):
		self.tiles.append(tile_data)
	def sort_tiles(self):
		self.tiles.sort(key=lambda t: t.tile_type)
		self.tile_type_to_tile_index = {}
		for idx, tile in enumerate(self.tiles):
			self.tile_type_to_tile_index[tile.tile_type] = idx

class NextpnrTileType:
	def sitewire_to_tilewire(self, sw):
		key = str(sw.site.primary.index) + "/" + sw.name()
		if key not in self.sitewire_to_tilewire_idx:
			# FIXME: can site wires have timing parameters?
			null_timing_class = self.timing.get_wire_class(r=0, c=0)
			nw = NextpnrWire(name=sw.name(), index=len(self.wires), intent=constid.make("INTENT_SITE_WIRE"), timing_class=null_timing_class)
			nw.is_site = True
			nw.site = sw.site.primary.index
			if sw.name() == "GND_WIRE":
				nw.intent = constid.make("INTENT_SITE_GND")
			self.wires.append(nw)
			self.sitewire_to_tilewire_idx[key] = nw.index
		return self.sitewire_to_tilewire_idx[key]

	def __init__(self, device, tile, timing):
		self.type = constid.make(tile.tile_type())
		self.index = -1
		self.timing = timing
		if tile.cell_timing() is not None:
			self.cell_timing = NextpnrTileCellTiming.from_sdf(tile.tile_type(), tile.cell_timing())
		else:
			self.cell_timing = None
		self.bels = []
		self.wires = []
		self.pips = []
		self.sitewire_to_tilewire_idx = {}
		# Site-pip dedup: (site primary index, bel constid, pin constid) -> pip
		# index of the emitted (primary-variant) representation.
		self.site_pip_by_key = {}
		# Import tile wires
		# Track GND_WIRE / VCC_WIRE tile-wire indices for the pseudo-pip bridges below.
		# (prjxray tags those with intent HVCCGNDOUT, not PSEUDO_GND, so the constant-
		# net router's walk-up cannot traverse them without an explicit bridging pip.)
		gnd_tile_wire_idx = None
		vcc_tile_wire_idx = None
		for wire in tile.wires():
			idx = len(self.wires)
			timing_class = self.timing.get_wire_class(r=wire.resistance(), c=wire.capacitance())
			self.wires.append(NextpnrWire(name=wire.name(), index=idx, intent=constid.make(wire.intent()),
										  timing_class=timing_class))
			if wire.name() == "GND_WIRE":
				gnd_tile_wire_idx = idx
			elif wire.name() == "VCC_WIRE":
				vcc_tile_wire_idx = idx
		null_timing_class = self.timing.get_wire_class(r=0, c=0)
		self.row_gnd_wire_index = len(self.wires)
		self.wires.append(NextpnrWire(name="PSEUDO_GND_WIRE_ROW", index=self.row_gnd_wire_index,
			intent=constid.make("PSEUDO_GND"), timing_class=null_timing_class))
		self.row_vcc_wire_index = len(self.wires)
		self.wires.append(NextpnrWire(name="PSEUDO_VCC_WIRE_ROW", index=self.row_vcc_wire_index,
			intent=constid.make("PSEUDO_VCC"), timing_class=null_timing_class))
		self.global_gnd_wire_index = len(self.wires)
		self.wires.append(NextpnrWire(name="PSEUDO_GND_WIRE_GLBL", index=self.global_gnd_wire_index,
			intent=constid.make("PSEUDO_GND"), timing_class=null_timing_class))
		self.global_vcc_wire_index = len(self.wires)
		self.wires.append(NextpnrWire(name="PSEUDO_VCC_WIRE_GLBL", index=self.global_vcc_wire_index,
			intent=constid.make("PSEUDO_VCC"), timing_class=null_timing_class))
		self.tile_wire_count = len(self.wires)
		# Bridge the row pseudo-GND/VCC wires (intent PSEUDO_GND/PSEUDO_VCC) to this
		# tile's actual GND_WIRE/VCC_WIRE so the router's constant-net walk-up can
		# always find a PSEUDO_GND/PSEUDO_VCC-intent source uphill. Restrict to INT
		# tile types (which is where prjxray puts the row-GND/VCC backbone).
		if tile.tile_type() in ("INT_L", "INT_R", "INT"):
			if gnd_tile_wire_idx is not None:
				self.add_pseudo_pip(self.row_gnd_wire_index, gnd_tile_wire_idx,
					pip_type=NextpnrPipType.CONST_DRIVER)
			if vcc_tile_wire_idx is not None:
				self.add_pseudo_pip(self.row_vcc_wire_index, vcc_tile_wire_idx,
					pip_type=NextpnrPipType.CONST_DRIVER)
		# Import sites
		for s in tile.sites():
			seen_pins = set() # set of (pinname, sitewire name)
			# Model-level BEL dedup: group by (site, bel_name) across site
			# variants BEFORE emission. Identical connectivity -> single BEL
			# representation from the primary variant; real connectivity
			# conflicts keep the primary copy and DROP the non-primary copy
			# (recorded in BEL_DEDUP_DROPPED, printed by bbaexport). Pins and
			# site pips below still iterate every variant unchanged (they
			# carry their own dedup/policy rules).
			emit_bels, merged_bels, dropped_bels = s.merged_variant_bels(
				z_fn=lambda bel: bels.get_bel_z_override(bel, 0))
			for bel_name, primary_variant, folded_variant in merged_bels:
				key = (tile.tile_type(), s.site_type(), bel_name)
				BEL_DEDUP_STATS[key] = BEL_DEDUP_STATS.get(key, 0) + 1
			for bel_name, kept_variant, dropped_variant, reason in dropped_bels:
				dkey = (tile.tile_type(), s.site_type(), bel_name)
				BEL_DEDUP_DROPPED[dkey] = BEL_DEDUP_DROPPED.get(dkey, 0) + 1
				if reason not in BEL_DEDUP_DROP_REASONS:
					BEL_DEDUP_DROP_REASONS[dkey] = reason
			for variant_idx, bel in emit_bels:
				self.add_bel(variant_idx, bel)
			for variant_idx, variant in enumerate(s.available_variants()):
				if variant in ("FIFO36E1", ): #unsupported atm
					continue
				sv = s.variant(variant)
				# Import site variant pins as site IO pips
				for pin in sv.pins():
					pin_key = (pin.name(), pin.site_wire().name())
					if pin_key not in seen_pins:
						self.add_site_io_pip(pin)
						seen_pins.add(pin_key)
				# Import site variant pips
				for spip in sv.pips():
					self.add_site_pip(variant_idx, spip)


		# Import pips
		is_xc7_logic = (tile.tile_type() in ("CLBLL_L", "CLBLL_R", "CLBLM_L", "CLBLM_R"))
		for p in tile.pips():
			# Exclude certain route-through pips that are broken or unsupported
			if p.is_route_thru() and p.src_wire().name().endswith("_CE_INT"):
				continue
			if p.is_route_thru() and is_xc7_logic:
				continue
			if p.is_route_thru() and "TFB" in p.dst_wire().name():
				continue
			if p.src_wire().name().startswith("CLK_BUFG_R_FBG_OUT"):
				continue
			if "CLK_HROW_CK_INT" in p.src_wire().name():
				continue
			np = self.add_pip(p, False)
			np.extra_data = 1 if p.is_route_thru() else 0
			if p.is_bidi():
				self.add_pip(p, True)
		# Add pseudo-bels driving Vcc and GND
		self.add_pseudo_bel(name="PSEUDO_GND_BEL", bel_type="PSEUDO_GND", pinname="Y", wire_idx=self.global_gnd_wire_index)
		self.add_pseudo_bel(name="PSEUDO_VCC_BEL", bel_type="PSEUDO_VCC", pinname="Y", wire_idx=self.global_vcc_wire_index)
		# Add pseudo global->row Vcc and GND pips
		self.add_pseudo_pip(from_wire=self.global_gnd_wire_index, to_wire=self.row_gnd_wire_index)
		self.add_pseudo_pip(from_wire=self.global_vcc_wire_index, to_wire=self.row_vcc_wire_index)

	def add_bel(self, site_variant_idx, bel):
		site = bel.site
		z = bels.get_bel_z_override(bel, len(self.bels))
		# Overriden z of -1 means we skip this bel
		if z == -1:
			return None
		name = bel.name()
		bt = bel.bel_type()
		prim_st = site.primary.site_type()
		if prim_st in ("IOB33M", "IOB33S", "IOB33", "IOB18M", "IOB18S", "IOB18"):
			name = site.site_type() + "/" + name
		nb = NextpnrBel(
			name=name, index=len(self.bels), 
			bel_type=bels.get_bel_type_override(bt),
			native_type=bt,
			site=site.primary.index, site_variant=site_variant_idx,
			site_type=site.site_type(),
			z=z, is_routing=(bel.bel_class() == "RBEL")
		)
		self.bels.append(nb)
		for pin in bel.pins():
			nport = NextpnrBelWire(
				name=constid.make(pin.name),
				port_type=lookup_port_type(pin.dir()),
				wire=self.sitewire_to_tilewire(pin.site_wire())
			)
			nb.belports.append(nport)
			self.wires[nport.wire].belpins.append(NextpnrBelPin(nb.index, pin.name))
		return nb

	def add_site_pip(self, site_variant_idx, sp):
		if "LUT" in sp.bel().bel_type():
			return None # ignore site LUT route-throughs
		bel_name = sp.bel().name()
		bel_pin = sp.bel_input()
		if (bel_name == "ADI1MUX" and bel_pin == "BDI1") or \
			(bel_name == "BDI1MUX" and bel_pin == "DI") or \
			(bel_name == "CDI1MUX" and bel_pin == "DI") or \
			(bel_name.startswith("TFBUSED")) or \
			(bel_name == "OMUX"):
			return None
		np_site = sp.site.primary.index
		np_bel = constid.make(bel_name)
		np_extra = constid.make(bel_pin)
		np_from = self.sitewire_to_tilewire(sp.src_wire())
		np_to = self.sitewire_to_tilewire(sp.dst_wire())
		# Model-level site-pip dedup: pips are enumerated per site variant, but
		# chipdb pip names are keyed by (site, bel, bel_input) -- emitting the
		# same triple twice makes getPipByName ambiguous. Fold identical
		# copies onto the primary-variant record; a copy with a genuine
		# connectivity conflict is DROPPED with a loud audit (artix7 packing
		# only uses primary-variant site pips).
		key = (np_site, np_bel, np_extra)
		if key in self.site_pip_by_key:
			existing = self.pips[self.site_pip_by_key[key]]
			stat_key = (self.type, sp.site.primary.site_type(), bel_name, bel_pin)
			if existing.from_wire == np_from and existing.to_wire == np_to:
				SITEPIP_DEDUP_STATS[stat_key] = SITEPIP_DEDUP_STATS.get(stat_key, 0) + 1
				return existing
			SITEPIP_DEDUP_DROPPED[stat_key] = (
				sp.site.primary.site_type(),
				sp.site.data.site_type,
				"SITEPIP_DEDUP_CONFLICT: site {} (primary type {}): pip {}/{} has "
				"wires {}->{} in variant {} but {}->{} in the kept record".format(
					sp.site.primary.name, sp.site.primary.site_type(),
					bel_name, bel_pin,
					existing.from_wire, existing.to_wire, site_variant_idx,
					np_from, np_to))
			return None
		# FIXME get from SDF
		timing_class = self.timing.get_pip_class(
			is_buffered=True,
			min_delay=10,
			max_delay=10,
			r=0,
			c=0
		)
		np = NextpnrPip(index=len(self.pips),
			from_wire=np_from,
			to_wire=np_to,
			timing_class=timing_class, pip_type=NextpnrPipType.SITE_INTERNAL
		)
		self.wires[np.from_wire].pips_dh.append(np.index)
		self.wires[np.to_wire].pips_uh.append(np.index)
		np.bel = np_bel
		np.site = np_site
		np.site_variant = site_variant_idx
		np.extra_data = np_extra
		self.site_pip_by_key[key] = np.index
		self.pips.append(np)
		return np

	def add_site_io_pip(self, pin):
		pn = pin.name()
		s = pin.site
		pindir = pin.dir()
		if pin.tile_wire() is None:
			return None # ignore pins that are not connected to a useful tile wire
		timing_class = self.timing.get_pip_class(
				is_buffered=False,
				min_delay=pin.min_delay(),
				max_delay=pin.max_delay(),
				r=pin.resistance(),
				c=pin.capacitance(),
			)
		if pindir in ("OUTPUT", "BIDIR"):
			if s.primary.site_type() == "IPAD" and pn == "O":
				return None
			if s.rel_xy()[0] == 0 and s.primary.site_type() == "SLICEL" and pin.site_wire().name() == "A":
				# Add ground pip
				self.add_pseudo_pip(self.row_gnd_wire_index, self.sitewire_to_tilewire(pin.site_wire()),
					pip_type=NextpnrPipType.CONST_DRIVER)
			np = NextpnrPip(index=len(self.pips),
				from_wire=self.sitewire_to_tilewire(pin.site_wire()),
				to_wire=pin.tile_wire().index,
				timing_class=timing_class, pip_type=NextpnrPipType.SITE_EXIT
			)
		else:
			if s.site_type() in ("SLICEL", "SLICEM"):
				# Add permuation pseudo-pips for LUT inputs
				swn = pin.site_wire().name()
				if len(swn) == 2 and swn[0] in "ABCDEFGH" and swn[1] in "123456":
					i = int(swn[1])
					for j in range(1, 7):
						if (i == 6) != (j == 6):
							continue # don't allow permutation of input 6
						pp = NextpnrPip(index=len(self.pips),
							from_wire=s.pin(swn[0] + str(j)).tile_wire().index,
							to_wire=self.sitewire_to_tilewire(pin.site_wire()),
							timing_class=timing_class, pip_type=NextpnrPipType.LUT_PERMUTATION)
						pp.extra_data = ("ABCDEFGH".index(swn[0]) << 8) | ((j - 1) << 4) | (i - 1)
						if s.rel_xy()[0] == 1:
							pp.extra_data |= (4 << 8)
						self.wires[pp.from_wire].pips_dh.append(pp.index)
						self.wires[pp.to_wire].pips_uh.append(pp.index)
						self.pips.append(pp)
					return None
			np = NextpnrPip(index=len(self.pips),
				from_wire=pin.tile_wire().index,
				to_wire=self.sitewire_to_tilewire(pin.site_wire()),
				timing_class=timing_class, pip_type=NextpnrPipType.SITE_ENTRANCE
			)
		self.wires[np.from_wire].pips_dh.append(np.index)
		self.wires[np.to_wire].pips_uh.append(np.index)
		self.pips.append(np)
		return np

	def add_pip(self, p, reverse):
		# Determine pip timing class
		timing_class = self.timing.get_pip_class(
			is_buffered=p.is_buffered(),
			min_delay=p.min_delay(),
			max_delay=p.max_delay(),
			r=p.resistance(),
			c=p.capacitance(),
		)
		np = NextpnrPip(index=len(self.pips),
			from_wire=(p.dst_wire() if reverse else p.src_wire()).index,
			to_wire=(p.src_wire() if reverse else p.dst_wire()).index,
			timing_class=timing_class, pip_type=NextpnrPipType.TILE_ROUTING
		)
		self.wires[np.from_wire].pips_dh.append(np.index)
		self.wires[np.to_wire].pips_uh.append(np.index)
		self.pips.append(np)
		return np

	def add_pseudo_pip(self, from_wire, to_wire, pip_type=NextpnrPipType.TILE_ROUTING):
		timing_class = self.timing.get_pip_class(is_buffered=0, min_delay=0, max_delay=0, r=0.001, c=0)
		np = NextpnrPip(index=len(self.pips),
			from_wire=from_wire, to_wire=to_wire,
			timing_class=timing_class, pip_type=pip_type
		)
		self.wires[np.from_wire].pips_dh.append(np.index)
		self.wires[np.to_wire].pips_uh.append(np.index)
		self.pips.append(np)
		return np

	def add_pseudo_bel(self, name, bel_type, pinname, wire_idx):
		nb = NextpnrBel(name=name, index=len(self.bels),
			bel_type=bel_type, native_type=bel_type,
			site=-1, site_variant=0, site_type="", z=len(self.bels), is_routing=False
		)
		nb.belports.append(NextpnrBelWire(name=constid.make(pinname), port_type=1, wire=wire_idx))
		self.wires[wire_idx].belpins.append(NextpnrBelPin(bel=nb.index, port=pinname))
		self.bels.append(nb)
