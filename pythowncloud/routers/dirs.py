"""Directory API: POST /mkdir/*, DELETE /dirs/*."""
from fastapi import APIRouter, Depends, HTTPException

from pythowncloud.application.services import StorageService
from pythowncloud.auth import verify_api_key_or_session
from pythowncloud.domain.exceptions import AlreadyExists, InvalidPath, NotAFolder, NotFound
from pythowncloud.infrastructure.handlers.dependencies import get_storage_service

router = APIRouter()


@router.delete("/dirs/{dir_path:path}")
async def delete_directory(
    dir_path: str,
    _auth: str = Depends(verify_api_key_or_session),
    storage: StorageService = Depends(get_storage_service),
):
    try:
        await storage.delete(dir_path, only="folder")
    except InvalidPath as e:
        raise HTTPException(status_code=403, detail=str(e))
    except NotFound:
        raise HTTPException(status_code=404, detail="Not found")
    except NotAFolder:
        raise HTTPException(status_code=400, detail="Not a directory")
    return {"path": dir_path, "message": "deleted"}


@router.post("/mkdir/{dir_path:path}")
async def make_directory(
    dir_path: str,
    _key: str = Depends(verify_api_key_or_session),
    storage: StorageService = Depends(get_storage_service),
):
    try:
        await storage.make_folder(dir_path, parents=True)
    except InvalidPath as e:
        raise HTTPException(status_code=403, detail=str(e))
    except (AlreadyExists, NotAFolder):
        raise HTTPException(status_code=409, detail="A file is in the way")
    return {"path": dir_path, "message": "created"}
