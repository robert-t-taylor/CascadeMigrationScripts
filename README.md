# Git instructions

```
git add . 
git commit -m "Initial commit"
gh repo create "robert-t-taylor/$(basename "$PWD")" --source=. --public --push
```
# Running the script

## Create & activate the virtual environment, then install requests and Pillow
```
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install requests pillow
```

## Run a dry run (MUST keep DRY_RUN=True in the script)
```
python move_cascade_images.py
```

## Run (MUST change to DRY_RUN=False in the script)
```
python move_cascade_images.py
```

## Run (MUST change to DRY_RUN=False in the script to move images and create resized variants)
```
python move_cascade_images_v2.py
```
