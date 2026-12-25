#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 realcs79
"""Generate isolated multi-ROI tile driver source from verified base d4b5c6ad.

Grounded strictly in official Raspberry Pi arducam_64mp.c (14b35093) full-res
mode_9152x6944_regs[] and L0 hardware capture results.
Adds V4L2 subdev .set_selection (V4L2_SEL_TGT_CROP) for dynamic digital crop
offset/size (0x0408-0x040f, 0x034c-0x034f) without inventing any new registers
or modifying existing repository files.
"""
import hashlib
import json
import re
from pathlib import Path

BASE_SHA256 = "d4b5c6ad759f14879dc48d762596931c39bcd9e31d7ec0869ff3d72f6db2a20f"


def replace_once(text, old, new):
    count = text.count(old)
    if count != 1:
        raise RuntimeError("expected 1 occurrence of %r, found %d" % (old[:80], count))
    return text.replace(old, new, 1)


def main():
    here = Path(__file__).resolve().parent
    root = here.parents[1]
    base = (root / "drivers/media/i2c/arducam_64mp.c").read_text(encoding="utf-8")
    actual_base_sha = hashlib.sha256(base.encode("utf-8")).hexdigest()
    if actual_base_sha != BASE_SHA256:
        raise RuntimeError("base SHA mismatch: %s != %s" % (actual_base_sha, BASE_SHA256))

    s = base

    # 1. Module marker parameter & multi-ROI tile constants
    marker_block = """/*
 * Multi-ROI digital crop tile driver for 9152x6944 sequential capture.
 * Read-only marker prevents accidental confusion with baseline KO (b065dbb1)
 * or fixed single-ROI trial KOs (L0/L1144).
 */
static unsigned int fullres_tiles_mode = 1;
module_param(fullres_tiles_mode, uint, 0444);
MODULE_PARM_DESC(fullres_tiles_mode,
		 "Multi-ROI tile driver marker (read-only = 1; do not override)");

/*
 * Digital crop bounds inside official Pi 9152x6944 output window (last 96 cols
 * of 9248 active array excluded) and RZ/V2L CRU limits (2800x4096; <=4088).
 * 8-pixel alignment preserves RGGB 2x2 phase, CRU 2x4 alignment, 4x4 cell
 * alignment, and supports both 4x2 (2336x3504, 2304x3504) and L0/L1144
 * calibration tiles (2288x1736, left=1144).
 */
#define ARDUCAM_64MP_TILE_CANVAS_W		9152U
#define ARDUCAM_64MP_TILE_CANVAS_H		6944U
#define ARDUCAM_64MP_TILE_MIN_W			320U
#define ARDUCAM_64MP_TILE_MAX_W			2800U
#define ARDUCAM_64MP_TILE_MIN_H			240U
#define ARDUCAM_64MP_TILE_MAX_H			4088U
#define ARDUCAM_64MP_TILE_ALIGN			8U
#define ARDUCAM_64MP_TILE_DEFAULT_W		2288U
#define ARDUCAM_64MP_TILE_DEFAULT_H		1736U
#define ARDUCAM_64MP_TILE_LINE_LENGTH		0xb6b2U
#define ARDUCAM_64MP_TILE_FRAME_LENGTH		0x1b76U
"""
    s = replace_once(
        s,
        "#include <media/v4l2-event.h>",
        "#include <media/v4l2-event.h>\n" + marker_block,
    )

    # 2. Remove unused binned/4K fixed register tables; retain exact Pi mode_9152x6944_regs[]
    for name in ("4624x3472", "3840x2160", "2312x1736", "1920x1080", "1280x720"):
        s, n = re.subn(
            r"/\* [^\n]* \*/\nstatic const struct arducam_64mp_reg mode_"
            + name
            + r"_regs\[\] = \{.*?\n\};\n\n?",
            "",
            s,
            flags=re.S,
        )
        if n != 1:
            raise RuntimeError("failed to prune mode_%s_regs (n=%d)" % (name, n))

    # 3. Replace supported_modes[] with single default unbinned tile template (L0 geometry 2288x1736)
    start = s.index("static const struct arducam_64mp_mode supported_modes[]")
    end = s.index("\n};", start) + 3
    mode_block = """static const struct arducam_64mp_mode supported_modes[] = {
	{
		/* Initial active state matches L0-verified 2288x1736 @ (0,0). */
		.width = ARDUCAM_64MP_TILE_DEFAULT_W,
		.height = ARDUCAM_64MP_TILE_DEFAULT_H,
		.line_length_pix = ARDUCAM_64MP_TILE_LINE_LENGTH,
		.crop = {
			.left = 0,
			.top = 0,
			.width = ARDUCAM_64MP_TILE_DEFAULT_W,
			.height = ARDUCAM_64MP_TILE_DEFAULT_H,
		},
		/* Metadata ratio for 46770 * 7030 / 900MHz (2.7375 fps measured on L0). */
		.timeperframe_default = {
			.numerator = 328793100,
			.denominator = 900000000,
		},
		.reg_list = {
			.num_of_regs = ARRAY_SIZE(mode_9152x6944_regs),
			.regs = mode_9152x6944_regs,
		},
	},
};"""
    s = s[:start] + mode_block + s[end:]
    s = replace_once(
        s,
        "#define ARDUCAM_64MP_DEFAULT_MODE_INDEX 5",
        "#define ARDUCAM_64MP_DEFAULT_MODE_INDEX 0",
    )

    # 4. Add mutable active_mode inside struct arducam_64mp
    s = replace_once(
        s,
        "\t/* Current mode */\n\tconst struct arducam_64mp_mode *mode;",
        "\t/* Current mode (always points to active_mode) */\n"
        "\tconst struct arducam_64mp_mode *mode;\n"
        "\tstruct arducam_64mp_mode active_mode;",
    )

    # 5. Add tile rectangle validator helper right before arducam_64mp_open()
    validator_fn = """static bool arducam_64mp_valid_tile_rect(const struct v4l2_rect *r)
{
	if (r->left < 0 || r->top < 0)
		return false;
	if (r->width < ARDUCAM_64MP_TILE_MIN_W ||
	    r->width > ARDUCAM_64MP_TILE_MAX_W)
		return false;
	if (r->height < ARDUCAM_64MP_TILE_MIN_H ||
	    r->height > ARDUCAM_64MP_TILE_MAX_H)
		return false;
	if ((((u32)r->left | (u32)r->top | r->width | r->height) &
	     (ARDUCAM_64MP_TILE_ALIGN - 1)) != 0)
		return false;
	if ((u64)(u32)r->left + r->width > ARDUCAM_64MP_TILE_CANVAS_W ||
	    (u64)(u32)r->top + r->height > ARDUCAM_64MP_TILE_CANVAS_H)
		return false;

	return true;
}

"""
    s = replace_once(
        s,
        "static int arducam_64mp_open(struct v4l2_subdev *sd, struct v4l2_subdev_fh *fh)",
        validator_fn + "static int arducam_64mp_open(struct v4l2_subdev *sd, struct v4l2_subdev_fh *fh)",
    )

    # 6. Update arducam_64mp_open() to initialize try_fmt/try_crop from current active_mode
    s = replace_once(
        s,
        "\t/* Initialize try_fmt for the image pad */\n"
        "\ttry_fmt_img->width = supported_modes[ARDUCAM_64MP_DEFAULT_MODE_INDEX].width;\n"
        "\ttry_fmt_img->height = supported_modes[ARDUCAM_64MP_DEFAULT_MODE_INDEX].height;",
        "\t/* Initialize try_fmt for the image pad */\n"
        "\ttry_fmt_img->width = arducam_64mp->active_mode.width;\n"
        "\ttry_fmt_img->height = arducam_64mp->active_mode.height;",
    )
    s = replace_once(
        s,
        "\t/* Initialize try_crop */\n"
        "\ttry_crop = v4l2_subdev_get_try_crop(sd, fh->pad, IMAGE_PAD);\n"
        "\t*try_crop = supported_modes[ARDUCAM_64MP_DEFAULT_MODE_INDEX].crop;",
        "\t/* Initialize try_crop */\n"
        "\ttry_crop = v4l2_subdev_get_try_crop(sd, fh->pad, IMAGE_PAD);\n"
        "\t*try_crop = arducam_64mp->active_mode.crop;",
    )

    # 7. Update enum_frame_size() to advertise valid CRU-bounded digital crop range
    s = replace_once(
        s,
        "\t\tif (fse->index >= ARRAY_SIZE(supported_modes))\n"
        "\t\t\treturn -EINVAL;\n\n"
        "\t\tif (fse->code != arducam_64mp_get_format_code(arducam_64mp))\n"
        "\t\t\treturn -EINVAL;\n\n"
        "\t\tfse->min_width = supported_modes[fse->index].width;\n"
        "\t\tfse->max_width = fse->min_width;\n"
        "\t\tfse->min_height = supported_modes[fse->index].height;\n"
        "\t\tfse->max_height = fse->min_height;",
        "\t\tif (fse->index > 0)\n"
        "\t\t\treturn -EINVAL;\n\n"
        "\t\tif (fse->code != arducam_64mp_get_format_code(arducam_64mp))\n"
        "\t\t\treturn -EINVAL;\n\n"
        "\t\tfse->min_width = ARDUCAM_64MP_TILE_MIN_W;\n"
        "\t\tfse->max_width = ARDUCAM_64MP_TILE_MAX_W;\n"
        "\t\tfse->min_height = ARDUCAM_64MP_TILE_MIN_H;\n"
        "\t\tfse->max_height = ARDUCAM_64MP_TILE_MAX_H;",
    )

    # 8. Lock frame_length to exact Pi full-res table value 7030 (matches L0 365.300ms)
    start = s.index("\n{\n", s.index("arducam_64mp_get_frame_length("))
    end = s.index("\n}", start) + 2
    s = (
        s[:start]
        + "\n{\n\treturn ARDUCAM_64MP_TILE_FRAME_LENGTH;\n}"
        + s[end:]
    )
    s = replace_once(
        s,
        "((1 << ARDUCAM_64MP_LONG_EXP_SHIFT_MAX) *\n"
        "\t\t\t\t  ARDUCAM_64MP_FRAME_LENGTH_MAX) - mode->height,",
        "ARDUCAM_64MP_TILE_FRAME_LENGTH - mode->height,",
    )

    # 9. Replace arducam_64mp_set_pad_format() so set_fmt preserves active crop offset
    #    and never silently reverts to a binned mode; reject ACTIVE changes while streaming.
    old_set_fmt = """static int arducam_64mp_set_pad_format(struct v4l2_subdev *sd,
				       struct v4l2_subdev_pad_config *sd_state,
				       struct v4l2_subdev_format *fmt)
{
	struct v4l2_mbus_framefmt *framefmt;
	const struct arducam_64mp_mode *mode;
	struct arducam_64mp *arducam_64mp = to_arducam_64mp(sd);

	if (fmt->pad >= NUM_PADS)
		return -EINVAL;

	mutex_lock(&arducam_64mp->mutex);

	if (fmt->pad == IMAGE_PAD) {
		/* Bayer order varies with flips */
		fmt->format.code = arducam_64mp_get_format_code(arducam_64mp);

		mode = v4l2_find_nearest_size(supported_modes,
					      ARRAY_SIZE(supported_modes),
					      width, height,
					      fmt->format.width,
					      fmt->format.height);
		arducam_64mp_update_image_pad_format(arducam_64mp, mode, fmt);
		if (fmt->which == V4L2_SUBDEV_FORMAT_TRY) {
			framefmt = v4l2_subdev_get_try_format(sd, sd_state,
							      fmt->pad);
			*framefmt = fmt->format;
		} else {
			arducam_64mp->mode = mode;
			arducam_64mp->fmt_code = fmt->format.code;
			arducam_64mp_set_framing_limits(arducam_64mp);
		}
#ifdef MEDIA_BUS_FMT_SENSOR_DATA
	} else {
		if (fmt->which == V4L2_SUBDEV_FORMAT_TRY) {
			framefmt = v4l2_subdev_get_try_format(sd, sd_state,
							      fmt->pad);
			*framefmt = fmt->format;
		} else {
			/* Only one embedded data mode is supported */
			arducam_64mp_update_metadata_pad_format(fmt);
		}
#endif
	}

	mutex_unlock(&arducam_64mp->mutex);

	return 0;
}"""

    new_set_fmt = """static int arducam_64mp_set_pad_format(struct v4l2_subdev *sd,
				       struct v4l2_subdev_pad_config *sd_state,
				       struct v4l2_subdev_format *fmt)
{
	struct v4l2_mbus_framefmt *framefmt;
	struct v4l2_rect *try_crop;
	struct v4l2_rect cand;
	struct arducam_64mp *arducam_64mp = to_arducam_64mp(sd);

	if (fmt->pad >= NUM_PADS)
		return -EINVAL;

	mutex_lock(&arducam_64mp->mutex);

	if (fmt->pad == IMAGE_PAD) {
		/* Bayer order varies with flips */
		fmt->format.code = arducam_64mp_get_format_code(arducam_64mp);

		if (fmt->which == V4L2_SUBDEV_FORMAT_TRY) {
			if (!sd_state) {
				mutex_unlock(&arducam_64mp->mutex);
				return -EINVAL;
			}
			try_crop = v4l2_subdev_get_try_crop(sd, sd_state,
							    fmt->pad);
			framefmt = v4l2_subdev_get_try_format(sd, sd_state,
							      fmt->pad);
			cand = *try_crop;
			cand.width = fmt->format.width;
			cand.height = fmt->format.height;
			if (!arducam_64mp_valid_tile_rect(&cand)) {
				cand.left = 0;
				cand.top = 0;
			}
			if (arducam_64mp_valid_tile_rect(&cand))
				*try_crop = cand;
			fmt->format.width = try_crop->width;
			fmt->format.height = try_crop->height;
			fmt->format.field = V4L2_FIELD_NONE;
			arducam_64mp_reset_colorspace(&fmt->format);
			*framefmt = fmt->format;
		} else {
			if (arducam_64mp->streaming) {
				mutex_unlock(&arducam_64mp->mutex);
				return -EBUSY;
			}
			cand = arducam_64mp->active_mode.crop;
			cand.width = fmt->format.width;
			cand.height = fmt->format.height;
			if (!arducam_64mp_valid_tile_rect(&cand)) {
				cand.left = 0;
				cand.top = 0;
			}
			if (arducam_64mp_valid_tile_rect(&cand)) {
				arducam_64mp->active_mode.crop = cand;
				arducam_64mp->active_mode.width = cand.width;
				arducam_64mp->active_mode.height = cand.height;
			}
			arducam_64mp->mode = &arducam_64mp->active_mode;
			arducam_64mp_update_image_pad_format(arducam_64mp,
							     arducam_64mp->mode,
							     fmt);
			arducam_64mp->fmt_code = fmt->format.code;
			arducam_64mp_set_framing_limits(arducam_64mp);
		}
#ifdef MEDIA_BUS_FMT_SENSOR_DATA
	} else {
		if (fmt->which == V4L2_SUBDEV_FORMAT_TRY) {
			framefmt = v4l2_subdev_get_try_format(sd, sd_state,
							      fmt->pad);
			*framefmt = fmt->format;
		} else {
			/* Only one embedded data mode is supported */
			arducam_64mp_update_metadata_pad_format(fmt);
		}
#endif
	}

	mutex_unlock(&arducam_64mp->mutex);

	return 0;
}"""
    s = replace_once(s, old_set_fmt, new_set_fmt)

    # 10. Update get_selection() bounds to 0-based 9152x6944 digital crop window
    #     and add strict set_selection() (V4L2_SEL_TGT_CROP, exact validation, -EBUSY if streaming).
    old_get_sel = """static int arducam_64mp_get_selection(struct v4l2_subdev *sd,
				      struct v4l2_subdev_pad_config *sd_state,
				      struct v4l2_subdev_selection *sel)
{
	switch (sel->target) {
	case V4L2_SEL_TGT_CROP: {
		struct arducam_64mp *arducam_64mp = to_arducam_64mp(sd);

		mutex_lock(&arducam_64mp->mutex);
		sel->r = *__arducam_64mp_get_pad_crop(arducam_64mp, sd_state,
						      sel->pad, sel->which);
		mutex_unlock(&arducam_64mp->mutex);

		return 0;
	}

	case V4L2_SEL_TGT_NATIVE_SIZE:
		sel->r.left = 0;
		sel->r.top = 0;
		sel->r.width = ARDUCAM_64MP_NATIVE_WIDTH;
		sel->r.height = ARDUCAM_64MP_NATIVE_HEIGHT;

		return 0;

	case V4L2_SEL_TGT_CROP_DEFAULT:
	case V4L2_SEL_TGT_CROP_BOUNDS:
		sel->r.left = ARDUCAM_64MP_PIXEL_ARRAY_LEFT;
		sel->r.top = ARDUCAM_64MP_PIXEL_ARRAY_TOP;
		sel->r.width = ARDUCAM_64MP_PIXEL_ARRAY_WIDTH;
		sel->r.height = ARDUCAM_64MP_PIXEL_ARRAY_HEIGHT;

		return 0;
	}

	return -EINVAL;
}"""

    new_get_set_sel = """static int arducam_64mp_get_selection(struct v4l2_subdev *sd,
				      struct v4l2_subdev_pad_config *sd_state,
				      struct v4l2_subdev_selection *sel)
{
	if (sel->pad != IMAGE_PAD)
		return -EINVAL;

	switch (sel->target) {
	case V4L2_SEL_TGT_CROP: {
		struct arducam_64mp *arducam_64mp = to_arducam_64mp(sd);
		const struct v4l2_rect *crop;

		mutex_lock(&arducam_64mp->mutex);
		crop = __arducam_64mp_get_pad_crop(arducam_64mp, sd_state,
						   sel->pad, sel->which);
		if (!crop) {
			mutex_unlock(&arducam_64mp->mutex);
			return -EINVAL;
		}
		sel->r = *crop;
		mutex_unlock(&arducam_64mp->mutex);

		return 0;
	}

	case V4L2_SEL_TGT_NATIVE_SIZE:
		sel->r.left = 0;
		sel->r.top = 0;
		sel->r.width = ARDUCAM_64MP_NATIVE_WIDTH;
		sel->r.height = ARDUCAM_64MP_NATIVE_HEIGHT;

		return 0;

	case V4L2_SEL_TGT_CROP_DEFAULT:
	case V4L2_SEL_TGT_CROP_BOUNDS:
		sel->r.left = 0;
		sel->r.top = 0;
		sel->r.width = ARDUCAM_64MP_TILE_CANVAS_W;
		sel->r.height = ARDUCAM_64MP_TILE_CANVAS_H;

		return 0;
	}

	return -EINVAL;
}

static int arducam_64mp_set_selection(struct v4l2_subdev *sd,
				      struct v4l2_subdev_pad_config *sd_state,
				      struct v4l2_subdev_selection *sel)
{
	struct arducam_64mp *arducam_64mp = to_arducam_64mp(sd);
	struct v4l2_rect *try_crop;
	struct v4l2_mbus_framefmt *try_fmt;

	if (sel->pad != IMAGE_PAD)
		return -EINVAL;

	if (sel->target != V4L2_SEL_TGT_CROP)
		return -EINVAL;

	if (sel->flags & ~(V4L2_SEL_FLAG_GE | V4L2_SEL_FLAG_LE))
		return -EINVAL;

	/* Strict exact validation: never round or clamp ROI silently. */
	if (!arducam_64mp_valid_tile_rect(&sel->r))
		return -EINVAL;

	mutex_lock(&arducam_64mp->mutex);

	if (sel->which == V4L2_SUBDEV_FORMAT_TRY) {
		if (!sd_state) {
			mutex_unlock(&arducam_64mp->mutex);
			return -EINVAL;
		}
		try_crop = v4l2_subdev_get_try_crop(sd, sd_state, sel->pad);
		try_fmt = v4l2_subdev_get_try_format(sd, sd_state, sel->pad);
		*try_crop = sel->r;
		try_fmt->width = sel->r.width;
		try_fmt->height = sel->r.height;
	} else if (sel->which == V4L2_SUBDEV_FORMAT_ACTIVE) {
		if (arducam_64mp->streaming) {
			mutex_unlock(&arducam_64mp->mutex);
			return -EBUSY;
		}
		arducam_64mp->active_mode.crop = sel->r;
		arducam_64mp->active_mode.width = sel->r.width;
		arducam_64mp->active_mode.height = sel->r.height;
		arducam_64mp->mode = &arducam_64mp->active_mode;
		arducam_64mp_set_framing_limits(arducam_64mp);
	} else {
		mutex_unlock(&arducam_64mp->mutex);
		return -EINVAL;
	}

	mutex_unlock(&arducam_64mp->mutex);

	return 0;
}"""
    s = replace_once(s, old_get_sel, new_get_set_sel)

    # 11. Wire .set_selection into v4l2_subdev_pad_ops
    s = replace_once(
        s,
        "\t.get_selection = arducam_64mp_get_selection,\n"
        "\t.enum_frame_size = arducam_64mp_enum_frame_size,",
        "\t.get_selection = arducam_64mp_get_selection,\n"
        "\t.set_selection = arducam_64mp_set_selection,\n"
        "\t.enum_frame_size = arducam_64mp_enum_frame_size,",
    )

    # 12. Update arducam_64mp_start_streaming():
    #     - Enforce hflip==0 && vflip==0 (preserve RGGB phase parity)
    #     - Write common regs + exact Pi mode_9152x6944_regs[]
    #     - Override only 0x0408..0x040f and 0x034c..0x034f for active tile crop
    #     - Apply V4L2 controls (__v4l2_ctrl_handler_setup)
    #     - Read back all 15 L0-verified registers BEFORE writing 0x0100=0x01
    old_start_stream = """/* Start streaming */
static int arducam_64mp_start_streaming(struct arducam_64mp *arducam_64mp)
{
	struct i2c_client *client = v4l2_get_subdevdata(&arducam_64mp->sd);
	const struct arducam_64mp_reg_list *reg_list;
	int ret;

	if (!arducam_64mp->common_regs_written) {
		ret = arducam_64mp_write_regs(arducam_64mp, mode_common_regs,
					      ARRAY_SIZE(mode_common_regs));

		if (ret) {
			dev_err(&client->dev, "%s failed to set common settings\\n",
				__func__);
			return ret;
		}
		arducam_64mp->common_regs_written = true;
	}

	/* Apply default values of current mode */
	reg_list = &arducam_64mp->mode->reg_list;
	ret = arducam_64mp_write_regs(arducam_64mp, reg_list->regs,
				      reg_list->num_of_regs);
	if (ret) {
		dev_err(&client->dev, "%s failed to set mode\\n", __func__);
		return ret;
	}

	/* Apply customized values from user */
	ret =  __v4l2_ctrl_handler_setup(arducam_64mp->sd.ctrl_handler);
	if (ret)
		return ret;

	/* set stream on register */
	return arducam_64mp_write_reg(arducam_64mp,
				      ARDUCAM_64MP_REG_MODE_SELECT,
				      ARDUCAM_64MP_REG_VALUE_08BIT,
				      ARDUCAM_64MP_MODE_STREAMING);
}"""

    new_start_stream = """/* Start streaming */
static int arducam_64mp_start_streaming(struct arducam_64mp *arducam_64mp)
{
	struct i2c_client *client = v4l2_get_subdevdata(&arducam_64mp->sd);
	const struct arducam_64mp_reg_list *reg_list;
	struct v4l2_rect crop;
	int ret;

	if (arducam_64mp->hflip->val || arducam_64mp->vflip->val) {
		dev_err(&client->dev,
			"TILES_ERR flip unsupported in multi-ROI tile mode (h=%d v=%d)\\n",
			arducam_64mp->hflip->val, arducam_64mp->vflip->val);
		return -EINVAL;
	}

	crop = arducam_64mp->active_mode.crop;
	if (!arducam_64mp_valid_tile_rect(&crop)) {
		dev_err(&client->dev,
			"TILES_ERR invalid active crop (%d,%d)/%ux%u\\n",
			crop.left, crop.top, crop.width, crop.height);
		return -EINVAL;
	}

	if (!arducam_64mp->common_regs_written) {
		ret = arducam_64mp_write_regs(arducam_64mp, mode_common_regs,
					      ARRAY_SIZE(mode_common_regs));

		if (ret) {
			dev_err(&client->dev, "%s failed to set common settings\\n",
				__func__);
			return ret;
		}
		arducam_64mp->common_regs_written = true;
	}

	/* Apply full-resolution unbinned base register table (exact Pi 14b35093) */
	reg_list = &arducam_64mp->mode->reg_list;
	ret = arducam_64mp_write_regs(arducam_64mp, reg_list->regs,
				      reg_list->num_of_regs);
	if (ret) {
		dev_err(&client->dev, "%s failed to set mode\\n", __func__);
		return ret;
	}

	/* Program only digital crop offset/size (0x0408..0x040f) and output size (0x034c..0x034f) */
	{
		const struct arducam_64mp_reg tile_crop_regs[] = {
			{ 0x0408, (u8)((u32)crop.left >> 8) },
			{ 0x0409, (u8)((u32)crop.left & 0xff) },
			{ 0x040a, (u8)((u32)crop.top >> 8) },
			{ 0x040b, (u8)((u32)crop.top & 0xff) },
			{ 0x040c, (u8)(crop.width >> 8) },
			{ 0x040d, (u8)(crop.width & 0xff) },
			{ 0x040e, (u8)(crop.height >> 8) },
			{ 0x040f, (u8)(crop.height & 0xff) },
			{ 0x034c, (u8)(crop.width >> 8) },
			{ 0x034d, (u8)(crop.width & 0xff) },
			{ 0x034e, (u8)(crop.height >> 8) },
			{ 0x034f, (u8)(crop.height & 0xff) },
		};

		ret = arducam_64mp_write_regs(arducam_64mp, tile_crop_regs,
					      ARRAY_SIZE(tile_crop_regs));
		if (ret) {
			dev_err(&client->dev, "%s failed to set tile crop regs\\n",
				__func__);
			return ret;
		}
	}

	/* Apply customized values from user (vblank/frame_length=7030, exposure, gains, orientation) */
	ret = __v4l2_ctrl_handler_setup(arducam_64mp->sd.ctrl_handler);
	if (ret)
		return ret;

	/* Read back all 15 L0-verified registers before enabling stream-on. */
	{
		const struct {
			u16 reg;
			u32 len;
			u32 expected;
		} verify_regs[] = {
			{ 0x0342, 2, ARDUCAM_64MP_TILE_LINE_LENGTH },
			{ 0x0340, 2, ARDUCAM_64MP_TILE_FRAME_LENGTH },
			{ 0x0344, 2, 0 },
			{ 0x0346, 2, 0 },
			{ 0x0348, 2, 9247 },
			{ 0x034a, 2, 6943 },
			{ 0x0900, 1, 0x00 },
			{ 0x0901, 1, 0x11 },
			{ 0x0902, 1, 0x0a },
			{ 0x0408, 2, (u32)crop.left },
			{ 0x040a, 2, (u32)crop.top },
			{ 0x040c, 2, crop.width },
			{ 0x040e, 2, crop.height },
			{ 0x034c, 2, crop.width },
			{ 0x034e, 2, crop.height },
		};
		unsigned int i;
		u32 observed;

		for (i = 0; i < ARRAY_SIZE(verify_regs); i++) {
			ret = arducam_64mp_read_reg(client,
						    verify_regs[i].reg,
						    verify_regs[i].len,
						    &observed);
			if (ret) {
				dev_err(&client->dev,
					"TILES_READBACK_IOERR reg=0x%04x ret=%d\\n",
					verify_regs[i].reg, ret);
				return ret;
			}
			if (observed != verify_regs[i].expected) {
				dev_err(&client->dev,
					"TILES_READBACK_MISMATCH reg=0x%04x observed=%u expected=%u\\n",
					verify_regs[i].reg, observed,
					verify_regs[i].expected);
				return -EIO;
			}
		}
	}

	dev_info(&client->dev,
		 "TILES_READBACK_OK left=%u top=%u width=%u height=%u frame=7030 line=46770 bin=00/11/0a\\n",
		 (u32)crop.left, (u32)crop.top, crop.width, crop.height);

	/* set stream on register */
	return arducam_64mp_write_reg(arducam_64mp,
				      ARDUCAM_64MP_REG_MODE_SELECT,
				      ARDUCAM_64MP_REG_VALUE_08BIT,
				      ARDUCAM_64MP_MODE_STREAMING);
}"""
    s = replace_once(s, old_start_stream, new_start_stream)

    # 13. Standby delay: 750 ms (> 2x L0 measured 365.300 ms frame period for safe LP-11 settle)
    s = replace_once(
        s,
        "#define ARDUCAM_64MP_STANDBY_MAX_MS\t\t100U",
        "#define ARDUCAM_64MP_STANDBY_MAX_MS\t\t750U",
    )
    start = s.index("\n{\n", s.index("arducam_64mp_standby_delay_ms("))
    end = s.index("\n}", start) + 2
    s = (
        s[:start]
        + "\n{\n\t/* >2x L0-measured 365.300ms frame period for safe LP-11 settling. */\n"
        "\treturn ARDUCAM_64MP_STANDBY_MAX_MS;\n}"
        + s[end:]
    )

    # 14. Enforce fullres_tiles_mode == 1 in probe() and initialize active_mode
    s = replace_once(
        s,
        "\tarducam_64mp = devm_kzalloc(&client->dev, sizeof(*arducam_64mp),",
        "\tif (fullres_tiles_mode != 1)\n"
        "\t\treturn -EINVAL;\n\n"
        "\tarducam_64mp = devm_kzalloc(&client->dev, sizeof(*arducam_64mp),",
    )
    s = replace_once(
        s,
        "\t/* Set the initial ACTIVE mode to the CRU draft default. */\n"
        "\tarducam_64mp->mode = &supported_modes[ARDUCAM_64MP_DEFAULT_MODE_INDEX];",
        "\t/* Set the initial ACTIVE mode to L0-verified 2288x1736 @ (0,0). */\n"
        "\tarducam_64mp->active_mode = supported_modes[ARDUCAM_64MP_DEFAULT_MODE_INDEX];\n"
        "\tarducam_64mp->mode = &arducam_64mp->active_mode;",
    )

    out_c = here / "arducam_64mp.c"
    out_mk = here / "Makefile"
    out_meta = here / "tiles-driver.json"

    out_c.write_text(s, encoding="utf-8", newline="\n")
    out_mk.write_text("# SPDX-License-Identifier: GPL-2.0-only\nobj-m += arducam_64mp.o\n", encoding="utf-8", newline="\n")

    report = {
        "driver": "arducam_64mp multi-ROI tiles (V4L2_SEL_TGT_CROP)",
        "license": "GPL-2.0",
        "experimental": True,
        "base_source_sha256": actual_base_sha,
        "source_sha256": hashlib.sha256(s.encode("utf-8")).hexdigest(),
        "marker_param": {"name": "fullres_tiles_mode", "value": 1, "mode": "0444"},
        "canvas_bounds": {"left": 0, "top": 0, "width": 9152, "height": 6944},
        "tile_limits": {
            "min_width": 320,
            "max_width": 2800,
            "min_height": 240,
            "max_height": 4088,
            "alignment": 8,
            "default_rect": {"left": 0, "top": 0, "width": 2288, "height": 1736},
        },
        "locked_timing": {
            "line_length_pix": 46770,
            "frame_length": 7030,
            "measured_period_ms_l0": 365.3,
            "standby_delay_ms": 750,
        },
        "dynamic_registers": [
            "0x0408", "0x0409", "0x040a", "0x040b",
            "0x040c", "0x040d", "0x040e", "0x040f",
            "0x034c", "0x034d", "0x034e", "0x034f",
        ],
        "readback_registers_count": 15,
        "flips_allowed": False,
        "streaming_crop_change_allowed": False,
    }
    out_meta.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
