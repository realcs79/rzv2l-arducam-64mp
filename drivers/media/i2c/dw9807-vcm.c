// SPDX-License-Identifier: GPL-2.0
// Copyright (C) 2018 Intel Corporation
/*
 * Linux 5.10 out-of-tree port draft for Dongwoon DW9807 / DW9817 VCM lens driver.
 *
 * Basis:
 * - Mainline Linux 5.10 drivers/media/i2c/dw9807-vcm.c (kernel-git blob
 *   438a44b76da80f1155fe7c4ec45f43e883e5fde1): register map 0x02..0x05,
 *   10-bit DAC 0..1023, V4L2_CID_FOCUS_ABSOLUTE, 16-step suspend/resume ramp.
 *   Note: mainline 5.10 has only "dongwoon,dw9807-vcm" and no separate dw9817
 *   driver file; dw9817-vcm was added in Raspberry Pi rpi-6.1.y.
 * - Raspberry Pi rpi-6.1.y drivers/media/i2c/dw9807-vcm.c:5-8, 303-315
 *   (SHA256 99607cb2b274...) & arch/arm/boot/dts/overlays/arducam-64mp.dtsi:29-34
 *   (SHA256 fcdde257921b...):
 *   - "dongwoon,dw9807-vcm": unidirectional, idle_pos=0, default_pos=0
 *   - "dongwoon,dw9817-vcm": bidirectional,  idle_pos=512, default_pos=480
 *   - VDD-supply = <&cam1_reg>, power-on settle >= 12 ms (10 ms + 2 ms)
 * - Runtime PM stays suspended on probe (no I2C I/O while shared cam1_reg P2_0
 *   is OFF), PM enabled before v4l2_async_register_subdev(), and VDD regulator
 *   enable/disable is strictly balanced across runtime resume/suspend.
 *
 * Target kernel: 5.10.175-cip29-gc197622df5 (Avnet RZBoard V2L).
 * Physical VCM silicon on UC-923 Rev.D1 is unverified until hardware testing;
 * Pi's dw9817-vcm configuration is used as the grounded baseline assumption.
 */

#include <linux/delay.h>
#include <linux/i2c.h>
#include <linux/iopoll.h>
#include <linux/module.h>
#include <linux/of.h>
#include <linux/of_device.h>
#include <linux/pm_runtime.h>
#include <linux/regulator/consumer.h>
#include <media/v4l2-async.h>
#include <media/v4l2-ctrls.h>
#include <media/v4l2-device.h>
#include <media/v4l2-subdev.h>

#define DW9807_MAX_FOCUS_POS	1023
/*
 * Minimum granularity for focus positions (1 gives maximum precision).
 */
#define DW9807_FOCUS_STEPS	1
/*
 * Step size for gradual lens ramp during runtime resume / suspend.
 */
#define DW9807_CTRL_STEPS	16
#define DW9807_CTRL_DELAY_US	1000
/*
 * Datasheet power-on stabilization time after enabling VDD-supply (cam1_reg /
 * P2_0): Pi dw9807-vcm.c notes 10 ms + 2 ms -> use minimum 12 ms (12-14 ms).
 */
#define DW9807_PW_MIN_DELAY_US	12000
#define DW9807_PW_DELAY_RANGE	2000

/*
 * STATUS register (0x05) bit 0 indicates BUSY while the DAC is updating.
 * Poll up to MAX_RETRY * DW9807_CTRL_DELAY_US (10 ms).
 */
#define MAX_RETRY		10

#define DW9807_CTL_ADDR		0x02
#define DW9807_MSB_ADDR		0x03
#define DW9807_LSB_ADDR		0x04
#define DW9807_STATUS_ADDR	0x05

struct dw9807_cfg {
	u16 idle_pos;
	u16 default_pos;
};

static const struct dw9807_cfg dw9807_chip_cfg = {
	.idle_pos = 0,
	.default_pos = 0,
};

static const struct dw9807_cfg dw9817_chip_cfg = {
	.idle_pos = 512,
	.default_pos = 480,
};

struct dw9807_device {
	struct v4l2_ctrl_handler ctrls_vcm;
	struct v4l2_subdev sd;
	struct regulator *vdd;
	u16 idle_pos;
	u16 current_val;
};

static inline struct dw9807_device *sd_to_dw9807_vcm(struct v4l2_subdev *subdev)
{
	return container_of(subdev, struct dw9807_device, sd);
}

static int dw9807_i2c_check(struct i2c_client *client)
{
	const char tx_data = DW9807_STATUS_ADDR;
	char rx_data = 0;
	int ret;

	ret = i2c_master_send(client, &tx_data, sizeof(tx_data));
	if (ret != sizeof(tx_data)) {
		dev_err(&client->dev, "I2C write STATUS address fail ret = %d\n",
			ret);
		return ret < 0 ? ret : -EIO;
	}

	ret = i2c_master_recv(client, &rx_data, sizeof(rx_data));
	if (ret != sizeof(rx_data)) {
		dev_err(&client->dev, "I2C read STATUS value fail ret = %d\n",
			ret);
		return ret < 0 ? ret : -EIO;
	}

	return rx_data & 0x01;
}

/*
 * Write 10-bit DAC position across MSB (0x03, bits [1:0]) and LSB (0x04,
 * bits [7:0]) in one 3-byte write after STATUS bit 0 (BUSY) clears.
 */
static int dw9807_set_dac(struct i2c_client *client, u16 data)
{
	const char tx_data[3] = {
		DW9807_MSB_ADDR,
		(data >> 8) & 0x03,
		data & 0xff,
	};
	int val, ret;

	ret = readx_poll_timeout(dw9807_i2c_check, client, val, val <= 0,
				 DW9807_CTRL_DELAY_US,
				 MAX_RETRY * DW9807_CTRL_DELAY_US);
	if (ret || val < 0) {
		dev_warn(&client->dev,
			 "Cannot write DAC: VCM busy or I2C failed (ret=%d val=%d)\n",
			 ret, val);
		return ret ? ret : val;
	}

	ret = i2c_master_send(client, tx_data, sizeof(tx_data));
	if (ret != sizeof(tx_data)) {
		dev_err(&client->dev, "I2C write MSB/LSB fail ret=%d\n", ret);
		return ret < 0 ? ret : -EIO;
	}

	return 0;
}

/*
 * Smoothly ramp DAC from start to target in DW9807_CTRL_STEPS increments
 * in either direction (supports both unidirectional idle_pos=0 and
 * bidirectional idle_pos=512).
 */
static int dw9807_ramp(struct i2c_client *client, int start, int target)
{
	int val = start;
	int ret;

	while (val != target) {
		if (val < target) {
			val += DW9807_CTRL_STEPS;
			if (val > target)
				val = target;
		} else {
			val -= DW9807_CTRL_STEPS;
			if (val < target)
				val = target;
		}

		ret = dw9807_set_dac(client, (u16)val);
		if (ret)
			return ret;

		usleep_range(DW9807_CTRL_DELAY_US, DW9807_CTRL_DELAY_US + 10);
	}

	return 0;
}

static int dw9807_set_ctrl(struct v4l2_ctrl *ctrl)
{
	struct dw9807_device *dev_vcm = container_of(ctrl->handler,
						     struct dw9807_device,
						     ctrls_vcm);
	struct i2c_client *client = v4l2_get_subdevdata(&dev_vcm->sd);
	int ret = 0;

	if (ctrl->id != V4L2_CID_FOCUS_ABSOLUTE)
		return -EINVAL;

	if (pm_runtime_get_if_in_use(&client->dev) == 0) {
		dev_vcm->current_val = ctrl->val;
		return 0;
	}

	ret = dw9807_set_dac(client, ctrl->val);
	if (!ret)
		dev_vcm->current_val = ctrl->val;

	pm_runtime_put(&client->dev);

	return ret;
}

static const struct v4l2_ctrl_ops dw9807_vcm_ctrl_ops = {
	.s_ctrl = dw9807_set_ctrl,
};

static int dw9807_open(struct v4l2_subdev *sd, struct v4l2_subdev_fh *fh)
{
	int ret;

	ret = pm_runtime_get_sync(sd->dev);
	if (ret < 0) {
		pm_runtime_put_noidle(sd->dev);
		return ret;
	}

	return 0;
}

static int dw9807_close(struct v4l2_subdev *sd, struct v4l2_subdev_fh *fh)
{
	pm_runtime_put(sd->dev);

	return 0;
}

static const struct v4l2_subdev_internal_ops dw9807_int_ops = {
	.open = dw9807_open,
	.close = dw9807_close,
};

static const struct v4l2_subdev_ops dw9807_ops = { };

static void dw9807_subdev_cleanup(struct dw9807_device *dw9807_dev)
{
	v4l2_async_unregister_subdev(&dw9807_dev->sd);
	v4l2_ctrl_handler_free(&dw9807_dev->ctrls_vcm);
	media_entity_cleanup(&dw9807_dev->sd.entity);
}

static int dw9807_init_controls(struct dw9807_device *dev_vcm)
{
	struct v4l2_ctrl_handler *hdl = &dev_vcm->ctrls_vcm;
	const struct v4l2_ctrl_ops *ops = &dw9807_vcm_ctrl_ops;

	v4l2_ctrl_handler_init(hdl, 1);

	v4l2_ctrl_new_std(hdl, ops, V4L2_CID_FOCUS_ABSOLUTE,
			  0, DW9807_MAX_FOCUS_POS, DW9807_FOCUS_STEPS,
			  dev_vcm->current_val);

	if (hdl->error)
		dev_err(dev_vcm->sd.dev, "%s fail error: 0x%x\n",
			__func__, hdl->error);
	dev_vcm->sd.ctrl_handler = hdl;
	return hdl->error;
}

static int __maybe_unused dw9807_vcm_suspend(struct device *dev)
{
	struct i2c_client *client = to_i2c_client(dev);
	struct v4l2_subdev *sd = i2c_get_clientdata(client);
	struct dw9807_device *dw9807_dev = sd_to_dw9807_vcm(sd);
	const char tx_data[2] = { DW9807_CTL_ADDR, 0x01 };
	int ret;

	/* Ramp back to zero-current idle_pos (512 for DW9817, 0 for DW9807) */
	ret = dw9807_ramp(client, dw9807_dev->current_val, dw9807_dev->idle_pos);
	if (ret)
		dev_warn(dev, "%s I2C failure during ramp to idle_pos=%u: %d\n",
			 __func__, dw9807_dev->idle_pos, ret);

	/* Power down VCM IC before disabling VDD regulator */
	ret = i2c_master_send(client, tx_data, sizeof(tx_data));
	if (ret != sizeof(tx_data))
		dev_warn(&client->dev, "I2C write CTL power-down fail ret = %d\n",
			 ret);

	regulator_disable(dw9807_dev->vdd);

	return 0;
}

static int __maybe_unused dw9807_vcm_resume(struct device *dev)
{
	struct i2c_client *client = to_i2c_client(dev);
	struct v4l2_subdev *sd = i2c_get_clientdata(client);
	struct dw9807_device *dw9807_dev = sd_to_dw9807_vcm(sd);
	const char tx_data[2] = { DW9807_CTL_ADDR, 0x00 };
	const char pd_data[2] = { DW9807_CTL_ADDR, 0x01 };
	int ret;

	ret = regulator_enable(dw9807_dev->vdd);
	if (ret) {
		dev_err(dev, "Failed to enable VDD regulator: %d\n", ret);
		return ret;
	}

	usleep_range(DW9807_PW_MIN_DELAY_US,
		     DW9807_PW_MIN_DELAY_US + DW9807_PW_DELAY_RANGE);

	/* Power on VCM IC */
	ret = i2c_master_send(client, tx_data, sizeof(tx_data));
	if (ret != sizeof(tx_data)) {
		dev_err(&client->dev, "I2C write CTL power-on fail ret = %d\n",
			ret);
		regulator_disable(dw9807_dev->vdd);
		return ret < 0 ? ret : -EIO;
	}

	/* Ramp smoothly from zero-current idle_pos to target current_val */
	if (dw9807_dev->current_val == dw9807_dev->idle_pos)
		ret = dw9807_set_dac(client, dw9807_dev->current_val);
	else
		ret = dw9807_ramp(client, dw9807_dev->idle_pos,
				  dw9807_dev->current_val);
	if (ret) {
		dev_err(dev, "%s I2C failure during ramp from %u to %u: %d\n",
			__func__, dw9807_dev->idle_pos,
			dw9807_dev->current_val, ret);
		(void)i2c_master_send(client, pd_data, sizeof(pd_data));
		regulator_disable(dw9807_dev->vdd);
		return ret;
	}

	return 0;
}

static int dw9807_probe(struct i2c_client *client)
{
	struct dw9807_device *dw9807_dev;
	const struct dw9807_cfg *cfg;
	int rval;

	dw9807_dev = devm_kzalloc(&client->dev, sizeof(*dw9807_dev),
				  GFP_KERNEL);
	if (!dw9807_dev)
		return -ENOMEM;

	cfg = of_device_get_match_data(&client->dev);
	if (!cfg)
		cfg = &dw9807_chip_cfg;
	dw9807_dev->idle_pos = cfg->idle_pos;
	dw9807_dev->current_val = cfg->default_pos;

	dw9807_dev->vdd = devm_regulator_get(&client->dev, "VDD");
	if (IS_ERR(dw9807_dev->vdd)) {
		if (PTR_ERR(dw9807_dev->vdd) != -EPROBE_DEFER)
			dev_err(&client->dev, "Failed to get VDD regulator\n");
		return PTR_ERR(dw9807_dev->vdd);
	}

	v4l2_i2c_subdev_init(&dw9807_dev->sd, client, &dw9807_ops);
	dw9807_dev->sd.flags |= V4L2_SUBDEV_FL_HAS_DEVNODE;
	dw9807_dev->sd.internal_ops = &dw9807_int_ops;

	rval = dw9807_init_controls(dw9807_dev);
	if (rval)
		goto err_cleanup;

	rval = media_entity_pads_init(&dw9807_dev->sd.entity, 0, NULL);
	if (rval < 0)
		goto err_cleanup;

	dw9807_dev->sd.entity.function = MEDIA_ENT_F_LENS;

	/*
	 * Enable runtime PM in suspended state BEFORE registering the async
	 * subdev so an immediate open() cannot race with PM initialization,
	 * and avoid probe-time I2C writes while shared cam1_reg (P2_0) is OFF.
	 */
	pm_runtime_set_suspended(&client->dev);
	pm_runtime_enable(&client->dev);

	rval = v4l2_async_register_subdev(&dw9807_dev->sd);
	if (rval < 0)
		goto err_pm_disable;

	dev_info(&client->dev,
		 "probed VCM (idle_pos=%u, default_pos=%u)\n",
		 dw9807_dev->idle_pos, dw9807_dev->current_val);

	return 0;

err_pm_disable:
	pm_runtime_disable(&client->dev);
err_cleanup:
	dw9807_subdev_cleanup(dw9807_dev);
	dev_err(&client->dev, "Probe failed: %d\n", rval);
	return rval;
}

static int dw9807_remove(struct i2c_client *client)
{
	struct v4l2_subdev *sd = i2c_get_clientdata(client);
	struct dw9807_device *dw9807_dev = sd_to_dw9807_vcm(sd);

	dw9807_subdev_cleanup(dw9807_dev);

	pm_runtime_disable(&client->dev);
	if (!pm_runtime_status_suspended(&client->dev))
		dw9807_vcm_suspend(&client->dev);
	pm_runtime_set_suspended(&client->dev);

	return 0;
}

static const struct of_device_id dw9807_of_table[] = {
	{ .compatible = "dongwoon,dw9807-vcm", .data = &dw9807_chip_cfg },
	{ .compatible = "dongwoon,dw9817-vcm", .data = &dw9817_chip_cfg },
	{ /* sentinel */ }
};
MODULE_DEVICE_TABLE(of, dw9807_of_table);

static const struct dev_pm_ops dw9807_pm_ops = {
	SET_SYSTEM_SLEEP_PM_OPS(pm_runtime_force_suspend,
				pm_runtime_force_resume)
	SET_RUNTIME_PM_OPS(dw9807_vcm_suspend, dw9807_vcm_resume, NULL)
};

static struct i2c_driver dw9807_i2c_driver = {
	.driver = {
		.name = "dw9807",
		.pm = &dw9807_pm_ops,
		.of_match_table = of_match_ptr(dw9807_of_table),
	},
	.probe_new = dw9807_probe,
	.remove = dw9807_remove,
};

module_i2c_driver(dw9807_i2c_driver);

MODULE_AUTHOR("Chiang, Alan");
MODULE_DESCRIPTION("DW9807/DW9817 VCM driver (Linux 5.10 RZBoard V2L draft)");
MODULE_LICENSE("GPL v2");
