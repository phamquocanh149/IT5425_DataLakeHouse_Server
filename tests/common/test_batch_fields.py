from climate_platform.common.batch_fields import derive_batch_fields


def test_nldas_filename_derives_product_and_hour():
    fields = derive_batch_fields(
        "nldas", "2022-05-02", "nldas_noah0125_h.a20220502.0900.020_processed.nc"
    )
    assert fields["product"] == "noah"
    assert fields["slot"] == fields["observation_time"]
    assert fields["slot"] is not None


def test_non_nldas_uses_source_date_midnight():
    fields = derive_batch_fields("usdm", "2022-06-28", "USDM_20220628_M.zip")
    assert fields["product"] is None
    assert fields["slot"] is not None


def test_unknown_inputs_are_null():
    fields = derive_batch_fields("usgs", "not-a-date", "file.bin")
    assert fields == {"product": None, "observation_time": None, "slot": None}
