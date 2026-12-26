"""List the sheets in the source workbook."""

from pathlib import Path

from openpyxl import load_workbook


def main():
    excel_path = Path(__file__).resolve().parent / "metadata" / "Wasteer_Data_Collection.xlsx"
    workbook = load_workbook(excel_path, read_only=True)
    try:
        print("Available sheets:")
        for sheet in workbook.sheetnames:
            print(sheet)
    finally:
        workbook.close()


if __name__ == "__main__":
    main()
