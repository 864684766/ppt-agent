"""模板下载公共入口，沿用对象存储大小和权限限制。"""
import asyncio
from fastapi import HTTPException
from api.templates.template_resource_dependencies import open_template_storage_client
from config.settings import Settings
from domain.templates.template_file_reader_contract import TemplateFileReader
from domain.templates.template_resource_catalog_contract import TemplateResourceError
from integrations.storage.s3_template_file_reader import S3TemplateFileReader


async def download_template(template_key: str, settings: Settings) -> bytes:
    def download() -> bytes:
        with open_template_storage_client(settings) as client:
            reader: TemplateFileReader = S3TemplateFileReader(
                client=client, bucket=settings.s3_template_bucket,
            )
            return reader.read_file(object_key=template_key, max_bytes=settings.s3_template_max_file_bytes)

    try:
        return await asyncio.to_thread(download)
    except TemplateResourceError as error:
        status = {
            "template_not_found": 404, "template_too_large": 413,
            "template_format_invalid": 422, "template_empty": 400,
            "storage_configuration_invalid": 503,
        }.get(error.code, 502)
        raise HTTPException(status, detail={"code": error.code, "message": str(error)}) from None

